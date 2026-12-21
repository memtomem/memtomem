"""Tests for ``mm session list/events --json`` scripting output (#331) and
``mm activity log --json`` ack output (#335)."""

from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli

from .helpers import set_home


def _mock_components(*, sessions=None, events=None, add_event=None):
    storage = SimpleNamespace(
        list_sessions=AsyncMock(return_value=list(sessions or [])),
        get_session_events=AsyncMock(return_value=list(events or [])),
        add_session_event=add_event if add_event is not None else AsyncMock(return_value=None),
    )
    return SimpleNamespace(storage=storage)


def _patched_cli_components(comp):
    @asynccontextmanager
    async def fake():
        yield comp

    return fake


def _create_session_call_args(mock: AsyncMock) -> tuple:
    """Return ``create_session`` positional args, tolerating future kwargs.

    The storage signature is ``create_session(session_id, agent_id,
    namespace, metadata)``. If the call site ever switches any field to a
    keyword, this helper merges kwargs back into the positional tuple so
    tests stay aligned with the contract instead of crashing on unpacking.
    """
    call = mock.await_args
    if call is None:  # pragma: no cover — defensive
        raise AssertionError("create_session was not awaited")
    keys = ("session_id", "agent_id", "namespace", "metadata")
    merged = list(call.args) + [None] * (len(keys) - len(call.args))
    for idx, key in enumerate(keys):
        if key in call.kwargs:
            merged[idx] = call.kwargs[key]
    return tuple(merged)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> CliRunner:
    """CliRunner with HOME isolated. The CLI bootstrap otherwise reads the
    developer's real ``~/.memtomem/config.json``; one that enables langfuse
    tracing (keys expected from env) makes the client's auth warning bleed
    into ``result.output`` and break the ``--json`` contract (#1508)."""
    set_home(monkeypatch, tmp_path)
    return CliRunner()


class TestSessionListJson:
    def test_happy_path(self, runner, monkeypatch):
        comp = _mock_components(
            sessions=[
                {
                    "id": "sess-1",
                    "agent_id": "claude",
                    "started_at": "2026-04-21T12:00:00",
                    "ended_at": "2026-04-21T13:00:00",
                },
                {
                    "id": "sess-2",
                    "agent_id": "codex",
                    "started_at": "2026-04-21T14:00:00",
                    "ended_at": None,
                },
            ]
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["session", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["count"] == 2
        assert [s["id"] for s in data["sessions"]] == ["sess-1", "sess-2"]
        assert data["sessions"][0]["status"] == "ended"
        assert data["sessions"][1]["status"] == "active"

    def test_empty(self, runner, monkeypatch):
        comp = _mock_components(sessions=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["session", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data == {"sessions": [], "count": 0}


class TestSessionListEmptyText:
    """The plain empty message names the filters that matched nothing (#2850)."""

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            ([], "No sessions found. Start one with `mm session start`."),
            (["--agent-id", "planner"], "No sessions found for --agent-id 'planner'."),
            (["--since", "2026-10-01"], "No sessions found since 2026-10-01."),
            (
                ["--agent-id", "planner", "--since", "2026-10-01"],
                "No sessions found for --agent-id 'planner' since 2026-10-01.",
            ),
        ],
        ids=["no-filter", "agent-id", "since", "both"],
    )
    def test_empty_message_names_filters(self, runner, monkeypatch, args, expected):
        comp = _mock_components(sessions=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["session", "list", *args])

        assert result.exit_code == 0, result.output
        assert result.output == expected + "\n"


class TestSessionEventsJson:
    def test_happy_path(self, runner, monkeypatch):
        comp = _mock_components(
            events=[
                {
                    "created_at": "2026-04-21T12:00:00",
                    "event_type": "tool_call",
                    "content": "ran tests",
                },
            ]
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["session", "events", "sess-1", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["session_id"] == "sess-1"
        assert data["count"] == 1
        assert data["events"][0]["event_type"] == "tool_call"

    def test_empty(self, runner, monkeypatch):
        comp = _mock_components(events=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["session", "events", "sess-empty", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data == {"session_id": "sess-empty", "events": [], "count": 0}

    def test_no_session_returns_error_shape(self, runner, monkeypatch):
        """With --json and no session_id argument + no active session, emit a
        parseable error shape on stdout instead of the text-path
        ClickException, and exit 1 like the text path: no session is a
        handled failure (#2596; exit 0 before)."""
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "events", "--json"])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data == {"error": "no_session"}

    def test_no_session_text_path_unchanged(self, runner, monkeypatch):
        """Without --json, the no-session path still raises ClickException so
        existing text callers aren't silently degraded."""
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "events"])
        assert result.exit_code != 0
        assert "No session ID provided" in result.output


class TestSessionEventsHints:
    def test_no_session_suggests_list_and_start(self, runner, monkeypatch):
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "events"])

        assert result.exit_code == 1
        assert "No session ID provided and no active session." in result.output
        output = " ".join(result.output.splitlines())
        assert "mm session list" in output
        assert "mm session start" in output

    @pytest.mark.parametrize("session_id", ["sess-missing", "sess-current"])
    def test_explicit_id_without_events_suggests_list(self, runner, monkeypatch, session_id):
        comp = _mock_components(events=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(
            "memtomem.cli.session_cmd._read_current_session", lambda: "sess-current"
        )

        result = runner.invoke(cli, ["session", "events", session_id])

        assert result.exit_code == 0
        comp.storage.get_session_events.assert_awaited_once_with(session_id)
        lines = result.stdout.splitlines()
        assert "No events for this session." in lines
        message_index = lines.index("No events for this session.")
        assert lines[message_index + 1 : message_index + 2] == [
            "Check the ID with: mm session list"
        ]

    def test_active_session_without_events_has_no_hint(self, runner, monkeypatch):
        comp = _mock_components(events=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(
            "memtomem.cli.session_cmd._read_current_session", lambda: "sess-current"
        )

        result = runner.invoke(cli, ["session", "events"])

        assert result.exit_code == 0
        comp.storage.get_session_events.assert_awaited_once_with("sess-current")
        lines = result.stdout.splitlines()
        assert "No events for this session." in lines
        assert all("mm session list" not in line for line in lines)


def _assert_one_warning_without_traceback(
    caplog: pytest.LogCaptureFixture, result, expected: str = "db is locked"
) -> None:
    """A failed activity write logs one WARNING naming the error, no traceback.

    Pinned on the record, not on stderr lines: the console handler wraps a
    long message across lines at narrow widths (#2605).
    """
    warnings = [
        r
        for r in caplog.records
        if r.name == "memtomem.cli.session_cmd" and r.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert expected in warnings[0].getMessage()
    assert warnings[0].exc_info is None
    # Non-empty first, so the traceback check is not passing on a stream
    # that captured nothing.
    assert result.stderr.strip()
    assert "Traceback" not in result.stderr


class TestActivityLogJson:
    """``mm activity log --json`` is write-side, so the ack shape uses an
    explicit ``ok`` discriminator (the success payload has no natural
    disambiguator like ``events: [...]``). Error shape intentionally diverges
    from ``session events --json``'s ``{"error": ...}`` — see the "JSON error
    shape" subsection of ``CONTRIBUTING.md`` for the read/write rule. If you
    change either this class's shape or ``TestSessionEventsJson``'s, update
    CONTRIBUTING.md in the same PR or the docs and tests will drift.

    Exit codes under --json (#2596): the ``no_active_session`` skip is a
    valid no-op (exit 0); ``invalid_meta`` and ``write_failed`` are failures
    (exit 1). Without --json, no session and a failed write print nothing on
    stdout and exit 0 for hook callers."""

    def test_success_emits_ok_ack(self, runner, monkeypatch):
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-1")

        result = runner.invoke(
            cli, ["activity", "log", "--type", "tool_call", "-c", "ran tests", "--json"]
        )
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data == {"ok": True, "session_id": "sess-1", "event_type": "tool_call"}
        comp.storage.add_session_event.assert_awaited_once()

    def test_no_active_session_emits_skip_ack(self, runner, monkeypatch):
        """With --json and no active session, emit a parseable skip ack on
        stdout (exit 0). Storage must not be touched."""
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: None)

        result = runner.invoke(cli, ["activity", "log", "-c", "x", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data == {"ok": False, "reason": "no_active_session"}
        comp.storage.add_session_event.assert_not_awaited()

    def test_write_failure_emits_error_ack(self, runner, monkeypatch, caplog):
        """--json surfaces a storage exception as ``{ok: false, reason:
        write_failed}`` and exits 1: a failed write must not look successful
        (#2596; exit 0 before)."""
        failing_add = AsyncMock(side_effect=RuntimeError("db is locked"))
        comp = _mock_components(add_event=failing_add)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-2")

        with caplog.at_level("WARNING", logger="memtomem.cli.session_cmd"):
            result = runner.invoke(cli, ["activity", "log", "-c", "boom", "--json"])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data == {"ok": False, "reason": "write_failed"}
        _assert_one_warning_without_traceback(caplog, result)

    def test_text_path_quiet_stdout_on_write_failure(self, runner, monkeypatch, caplog):
        """Without --json a failed write prints nothing on stdout and exits 0
        — the hook contract the --json exit change must not reach. The one
        warning names the error without a traceback (#2605)."""
        failing_add = AsyncMock(side_effect=RuntimeError("db is locked"))
        comp = _mock_components(add_event=failing_add)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-2")

        with caplog.at_level("WARNING", logger="memtomem.cli.session_cmd"):
            result = runner.invoke(cli, ["activity", "log", "-c", "boom"])
        assert result.exit_code == 0
        assert result.stdout == ""
        failing_add.assert_awaited_once()
        _assert_one_warning_without_traceback(caplog, result)

    def test_write_failure_without_a_message_names_the_exception(self, runner, monkeypatch, caplog):
        """With the traceback gone, an empty ``str(exc)`` must still say what failed."""
        failing_add = AsyncMock(side_effect=TimeoutError())
        comp = _mock_components(add_event=failing_add)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-2")

        with caplog.at_level("WARNING", logger="memtomem.cli.session_cmd"):
            result = runner.invoke(cli, ["activity", "log", "-c", "boom"])
        assert result.exit_code == 0
        _assert_one_warning_without_traceback(caplog, result, "TimeoutError")

    def test_text_path_silent_on_success(self, runner, monkeypatch):
        """Without --json the silent contract is preserved — no stdout, exit 0."""
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-3")

        result = runner.invoke(cli, ["activity", "log", "-c", "quiet"])
        assert result.exit_code == 0
        assert result.output == ""
        comp.storage.add_session_event.assert_awaited_once()

    def test_text_path_silent_on_no_session(self, runner, monkeypatch):
        """Without --json, the no-session path is silent — hook callers rely
        on this contract and must not see stray stdout."""
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: None)

        result = runner.invoke(cli, ["activity", "log", "-c", "quiet"])
        assert result.exit_code == 0
        assert result.output == ""

    def test_invalid_meta_emits_invalid_meta_ack(self, runner, monkeypatch):
        """Malformed --meta under --json emits {ok: false, reason:
        invalid_meta} and exits 1 (#2596; exit 0 before). Storage must not be
        touched — the parse error happens before the async call."""
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-1")

        result = runner.invoke(cli, ["activity", "log", "-c", "x", "--meta", "{oops", "--json"])
        assert result.exit_code == 1
        data = json.loads(result.stdout)
        assert data == {"ok": False, "reason": "invalid_meta"}
        comp.storage.add_session_event.assert_not_awaited()

    def test_invalid_meta_text_path_bubbles(self, runner, monkeypatch):
        """Malformed --meta without --json lets the JSONDecodeError bubble to
        Click so a hook author mistyping meta sees the traceback.
        Intentional per issue #338 — the silent-by-default hook contract is
        about the *write* failure mode, not programmer input errors."""
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-2")

        result = runner.invoke(cli, ["activity", "log", "-c", "x", "--meta", "{oops"])
        assert result.exit_code != 0
        assert isinstance(result.exception, json.JSONDecodeError)
        comp.storage.add_session_event.assert_not_awaited()


class TestSessionStartNamespaceDerivation:
    """``mm session start --agent-id <id>`` derives ``agent-runtime:<id>``,
    mirroring ``mem_session_start`` MCP behavior (PR #475). Until this fix
    the CLI silently lost ``--agent-id`` for namespace derivation, leaving
    sessions in ``default`` despite the multi-agent contract advertised on
    the public page."""

    @staticmethod
    def _comp_with_create_spy() -> tuple[SimpleNamespace, AsyncMock]:
        create_session = AsyncMock(return_value=None)
        comp = SimpleNamespace(storage=SimpleNamespace(create_session=create_session))
        return comp, create_session

    def test_default_agent_lands_in_default_ns(self, runner, monkeypatch):
        comp, create_session = self._comp_with_create_spy()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(
            "memtomem.cli.session_cmd._write_current_session", lambda _session_id: None
        )

        result = runner.invoke(cli, ["session", "start"])
        assert result.exit_code == 0, result.output
        create_session.assert_awaited_once()
        call_args = _create_session_call_args(create_session)
        agent_id, ns = call_args[1], call_args[2]
        assert agent_id == "default"
        assert ns == "default"
        assert "Namespace: default" in result.output

    def test_agent_id_derives_agent_runtime_namespace(self, runner, monkeypatch):
        comp, create_session = self._comp_with_create_spy()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(
            "memtomem.cli.session_cmd._write_current_session", lambda _session_id: None
        )

        result = runner.invoke(cli, ["session", "start", "--agent-id", "planner"])
        assert result.exit_code == 0, result.output
        call_args = _create_session_call_args(create_session)
        agent_id, ns = call_args[1], call_args[2]
        assert agent_id == "planner"
        assert ns == "agent-runtime:planner"
        assert "Namespace: agent-runtime:planner" in result.output

    def test_explicit_namespace_overrides_agent_id(self, runner, monkeypatch):
        comp, create_session = self._comp_with_create_spy()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(
            "memtomem.cli.session_cmd._write_current_session", lambda _session_id: None
        )

        result = runner.invoke(
            cli,
            ["session", "start", "--agent-id", "planner", "--namespace", "custom"],
        )
        assert result.exit_code == 0, result.output
        call_args = _create_session_call_args(create_session)
        agent_id, ns = call_args[1], call_args[2]
        assert agent_id == "planner"
        assert ns == "custom"
        assert "Namespace: custom" in result.output


class TestSessionWrapNamespaceDerivation:
    """``mm session wrap --agent-id <id>`` derives the same
    ``agent-runtime:<id>`` namespace as ``mm session start``. Without this,
    the CLI fix would close half of gap G2 — `wrap` is the headless surface
    most users hit when invoking sub-agents (`mm session wrap -- claude -p
    "..."`), and it had a hard-coded ``"default"`` namespace regardless of
    ``--agent-id``."""

    @staticmethod
    def _comp_with_storage_spies() -> tuple[SimpleNamespace, AsyncMock]:
        create_session = AsyncMock(return_value=None)
        end_session = AsyncMock(return_value=None)
        get_session_events = AsyncMock(return_value=[])
        comp = SimpleNamespace(
            storage=SimpleNamespace(
                create_session=create_session,
                end_session=end_session,
                get_session_events=get_session_events,
            )
        )
        return comp, create_session

    @staticmethod
    def _patch_runtime(monkeypatch, comp):
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._write_current_session", lambda _id: None)
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)
        # Avoid spawning the wrapped subprocess.
        monkeypatch.setattr(
            "subprocess.run",
            lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
        )

    def test_wrap_default_headless_derives_agent_runtime_namespace(self, runner, monkeypatch):
        comp, create_session = self._comp_with_storage_spies()
        self._patch_runtime(monkeypatch, comp)

        result = runner.invoke(cli, ["session", "wrap", "--", "true"])
        assert result.exit_code == 0, result.output
        call_args = _create_session_call_args(create_session)
        assert call_args[1] == "headless"
        assert call_args[2] == "agent-runtime:headless"

    def test_wrap_explicit_agent_id_derives_namespace(self, runner, monkeypatch):
        comp, create_session = self._comp_with_storage_spies()
        self._patch_runtime(monkeypatch, comp)

        result = runner.invoke(cli, ["session", "wrap", "--agent-id", "planner", "--", "true"])
        assert result.exit_code == 0, result.output
        call_args = _create_session_call_args(create_session)
        assert call_args[1] == "planner"
        assert call_args[2] == "agent-runtime:planner"

    def test_wrap_default_token_lands_in_default_ns(self, runner, monkeypatch):
        """Edge case: explicit ``--agent-id default`` (the legacy reserved
        token) falls through to the ``default`` namespace, matching the
        contract on `mem_session_start` (only non-default agent_ids derive
        ``agent-runtime:*``)."""
        comp, create_session = self._comp_with_storage_spies()
        self._patch_runtime(monkeypatch, comp)

        result = runner.invoke(cli, ["session", "wrap", "--agent-id", "default", "--", "true"])
        assert result.exit_code == 0, result.output
        call_args = _create_session_call_args(create_session)
        assert call_args[1] == "default"
        assert call_args[2] == "default"


class TestSessionEndSummaryProvenance:
    """``mm session end`` and ``mm session wrap`` record a summary's origin
    as ``manual`` (caller-supplied or CLI-synthesized, not the server's
    write-provenance selection) — but only when there is a summary to
    describe. Ending with none leaves the origin absent (#1913)."""

    @staticmethod
    def _end_spy_comp(events=None):
        end_session = AsyncMock(return_value=None)
        comp = SimpleNamespace(
            storage=SimpleNamespace(
                end_session=end_session,
                get_session_events=AsyncMock(return_value=list(events or [])),
                scratch_cleanup=AsyncMock(return_value=0),
                create_session=AsyncMock(return_value=None),
            )
        )
        return comp, end_session

    @staticmethod
    def _end_metadata(end_session: AsyncMock) -> dict:
        return end_session.await_args.args[2]

    def test_explicit_summary_records_manual(self, runner, monkeypatch):
        comp, end_session = self._end_spy_comp()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-1")
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "end", "--summary", "hand notes"])
        assert result.exit_code == 0, result.output
        assert self._end_metadata(end_session)["summary_provenance"] == "manual"

    def test_auto_built_summary_records_manual(self, runner, monkeypatch):
        comp, end_session = self._end_spy_comp(
            events=[{"event_type": "add"}, {"event_type": "add"}]
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-1")
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "end", "--auto"])
        assert result.exit_code == 0, result.output
        assert self._end_metadata(end_session)["summary_provenance"] == "manual"

    def test_no_summary_records_no_provenance(self, runner, monkeypatch):
        comp, end_session = self._end_spy_comp()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: "sess-1")
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)

        result = runner.invoke(cli, ["session", "end"])
        assert result.exit_code == 0, result.output
        assert "summary_provenance" not in self._end_metadata(end_session)

    def test_wrap_synthesized_summary_records_manual(self, runner, monkeypatch):
        comp, end_session = self._end_spy_comp()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._write_current_session", lambda _id: None)
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)
        monkeypatch.setattr(
            "subprocess.run",
            lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
        )

        result = runner.invoke(cli, ["session", "wrap", "--", "true"])
        assert result.exit_code == 0, result.output
        assert self._end_metadata(end_session)["summary_provenance"] == "manual"


class TestSessionEndJson:
    """``mm session end --json`` is a write ack with an ``ok`` flag (#2596):
    ``{"ok": true, ...}`` on success, ``{"ok": false, "reason": ...}`` with
    exit 1 on a handled failure (no session, a Click error, a storage
    failure). The text path is unchanged."""

    @staticmethod
    def _patch(monkeypatch, *, session_id="sess-1", events=None):
        comp, end_session = TestSessionEndSummaryProvenance._end_spy_comp(events=events)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: session_id)
        monkeypatch.setattr("memtomem.cli.session_cmd._clear_current_session", lambda: None)
        return end_session

    def test_success_emits_ok_ack(self, runner, monkeypatch):
        end_session = self._patch(monkeypatch, events=[{"event_type": "add"}])

        result = runner.invoke(cli, ["session", "end", "--summary", "done", "--json"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {
            "ok": True,
            "session_id": "sess-1",
            "summary": "done",
            "event_count": 1,
        }
        end_session.assert_awaited_once()

    def test_no_session_emits_ok_false_and_exits_1(self, runner, monkeypatch):
        end_session = self._patch(monkeypatch, session_id=None)

        result = runner.invoke(cli, ["session", "end", "--json"])

        assert result.exit_code == 1
        assert result.stdout.startswith("{"), result.stdout
        data = json.loads(result.stdout)
        assert data["ok"] is False
        assert set(data) == {"ok", "reason"}
        assert data["reason"].startswith("No active session")
        assert result.stderr == ""
        end_session.assert_not_awaited()

    def test_text_path_unchanged(self, runner, monkeypatch):
        self._patch(monkeypatch)

        result = runner.invoke(cli, ["session", "end", "--summary", "done"])

        assert result.exit_code == 0, result.output
        assert result.stdout == "Session ended: sess-1\n  Summary: done\n"


class TestSessionStartIdempotent:
    """``mm session start --idempotent`` / ``--auto-end-stale`` / ``--json``
    are the SessionStart hook primitives defined in
    ``memtomem-docs/memtomem/planning/hooks-session-cli-rfc.md``. Each test
    here pins one of the five behaviours from the RFC's verification plan.
    """

    @staticmethod
    def _comp(*, current_row: dict | None = None, stale: list[dict] | None = None):
        return SimpleNamespace(
            storage=SimpleNamespace(
                create_session=AsyncMock(return_value=None),
                # ``True``: the row was still open and was ended (see
                # ``end_session(bypasses_drain=True)``).
                end_session=AsyncMock(return_value=True),
                get_session=AsyncMock(return_value=current_row),
                find_stale_active_sessions=AsyncMock(return_value=list(stale or [])),
            )
        )

    @staticmethod
    def _patch(monkeypatch, comp, current_id: str | None) -> None:
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr("memtomem.cli.session_cmd._read_current_session", lambda: current_id)
        monkeypatch.setattr("memtomem.cli.session_cmd._write_current_session", lambda _id: None)

    @staticmethod
    def _row(session_id: str, agent_id: str, *, ended: bool = False) -> dict:
        return {
            "id": session_id,
            "agent_id": agent_id,
            "started_at": "2026-04-29T00:00:00",
            "ended_at": "2026-04-29T01:00:00" if ended else None,
            "summary": "manual" if ended else None,
            "namespace": f"agent-runtime:{agent_id}",
            "metadata": "{}",
        }

    def test_idempotent_same_agent_returns_existing(self, runner, monkeypatch):
        existing_id = "11111111-1111-1111-1111-111111111111"
        comp = self._comp(current_row=self._row(existing_id, "claude-code"))
        self._patch(monkeypatch, comp, existing_id)

        result = runner.invoke(
            cli,
            ["session", "start", "--agent-id", "claude-code", "--idempotent", "--json"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["session_id"] == existing_id
        assert data["resumed"] is True
        assert data["auto_ended"] == []
        comp.storage.create_session.assert_not_awaited()
        comp.storage.end_session.assert_not_awaited()

    def test_idempotent_cross_agent_ends_old_starts_new(self, runner, monkeypatch):
        existing_id = "22222222-2222-2222-2222-222222222222"
        comp = self._comp(current_row=self._row(existing_id, "claude-code"))
        self._patch(monkeypatch, comp, existing_id)

        result = runner.invoke(
            cli,
            ["session", "start", "--agent-id", "codex", "--idempotent", "--json"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["resumed"] is False
        assert data["session_id"] != existing_id
        assert existing_id in data["auto_ended"]
        comp.storage.end_session.assert_awaited_once()
        comp.storage.create_session.assert_awaited_once()

    def test_idempotent_manual_end_then_start_creates_fresh(self, runner, monkeypatch):
        ended_id = "33333333-3333-3333-3333-333333333333"
        comp = self._comp(current_row=self._row(ended_id, "claude-code", ended=True))
        self._patch(monkeypatch, comp, ended_id)

        result = runner.invoke(
            cli,
            ["session", "start", "--agent-id", "claude-code", "--idempotent", "--json"],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["resumed"] is False
        assert data["session_id"] != ended_id
        assert data["auto_ended"] == []
        comp.storage.end_session.assert_not_awaited()
        comp.storage.create_session.assert_awaited_once()

    def test_auto_end_stale_closes_old_active(self, runner, monkeypatch):
        stale_id = "44444444-4444-4444-4444-444444444444"
        comp = self._comp(stale=[self._row(stale_id, "claude-code")])
        self._patch(monkeypatch, comp, None)

        result = runner.invoke(
            cli,
            [
                "session",
                "start",
                "--agent-id",
                "claude-code",
                "--auto-end-stale",
                "24h",
                "--json",
            ],
        )
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["resumed"] is False
        assert stale_id in data["auto_ended"]
        comp.storage.end_session.assert_awaited_once_with(
            stale_id,
            "auto-ended after 24h inactivity",
            {"auto_ended": True, "reason": "stale"},
            bypasses_drain=True,
        )
        comp.storage.find_stale_active_sessions.assert_awaited_once()
        cutoff_arg = comp.storage.find_stale_active_sessions.await_args.args[0]
        # ISO-8601 second-precision timestamp, sane millennium prefix.
        assert isinstance(cutoff_arg, str) and cutoff_arg.startswith("20")

    def test_json_output_shape(self, runner, monkeypatch):
        """``--json`` emits exactly the three keys defined in the RFC,
        regardless of which path produced the session.
        """
        comp = self._comp(current_row=None)
        self._patch(monkeypatch, comp, None)

        result = runner.invoke(cli, ["session", "start", "--agent-id", "claude-code", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert set(data.keys()) == {"session_id", "resumed", "auto_ended"}
        assert isinstance(data["session_id"], str) and data["session_id"]
        assert data["resumed"] is False
        assert data["auto_ended"] == []

    def test_text_mode_breakdown_by_reason(self, runner, monkeypatch):
        """Text mode preserves the stale-vs-cross-agent split that the JSON
        flat list intentionally drops. Both reasons firing in the same call
        produces a ``(N stale, M cross-agent)`` suffix; pinning here so a
        future refactor can't silently regress to a single bare count."""
        stale_id = "55555555-5555-5555-5555-555555555555"
        cross_id = "66666666-6666-6666-6666-666666666666"
        comp = self._comp(
            current_row=self._row(cross_id, "claude-code"),
            stale=[self._row(stale_id, "claude-code")],
        )
        self._patch(monkeypatch, comp, cross_id)

        result = runner.invoke(
            cli,
            [
                "session",
                "start",
                "--agent-id",
                "codex",
                "--idempotent",
                "--auto-end-stale",
                "24h",
            ],
        )
        assert result.exit_code == 0, result.output
        assert "Auto-ended 2 session(s)" in result.output
        assert "1 stale" in result.output
        assert "1 cross-agent" in result.output

    def test_invalid_duration_raises_bad_parameter(self, runner, monkeypatch):
        """Hook authors mistyping ``--auto-end-stale`` see a useful Click
        error instead of a stack trace. Pinned because the parser is
        bespoke (no library helper) and silent acceptance would land bad
        cutoffs in production hooks."""
        comp = self._comp(current_row=None)
        self._patch(monkeypatch, comp, None)

        result = runner.invoke(
            cli,
            [
                "session",
                "start",
                "--agent-id",
                "claude-code",
                "--auto-end-stale",
                "forever",
            ],
        )
        assert result.exit_code != 0
        assert "invalid duration" in result.output.lower()
        comp.storage.find_stale_active_sessions.assert_not_awaited()
        comp.storage.create_session.assert_not_awaited()

    @pytest.mark.parametrize(
        "duration",
        [
            "1000000000d",  # beyond timedelta's own range
            "800000d",  # a valid timedelta, but now minus it is before year 1
        ],
    )
    def test_oversized_duration_raises_bad_parameter(self, runner, monkeypatch, duration):
        comp = self._comp(current_row=None)
        self._patch(monkeypatch, comp, None)

        result = runner.invoke(
            cli,
            ["session", "start", "--agent-id", "claude-code", "--auto-end-stale", duration],
        )
        assert result.exit_code == 2, result.output
        assert isinstance(result.exception, SystemExit)
        assert f"duration '{duration}' is too large." in result.output
        comp.storage.find_stale_active_sessions.assert_not_awaited()
        comp.storage.create_session.assert_not_awaited()

    def test_auto_end_stale_warns_when_cap_hit(self, runner, monkeypatch, caplog):
        """When ``find_stale_active_sessions`` returns ``_STALE_CLEANUP_BATCH``
        rows the CLI emits a ``logger.warning`` so the next hook fire knows
        a backlog remains. Pinned because the warning is the only signal
        that the cap was hit — without it a long-tail orphan list would
        drain silently across many invocations and operators wouldn't know
        anything was unusual.
        """
        cap = 2
        monkeypatch.setattr("memtomem.cli.session_cmd._STALE_CLEANUP_BATCH", cap)
        stale_rows = [self._row(f"orphan-{i}", "claude-code") for i in range(cap)]
        comp = self._comp(stale=stale_rows)
        self._patch(monkeypatch, comp, None)

        with caplog.at_level("WARNING", logger="memtomem.cli.session_cmd"):
            result = runner.invoke(
                cli,
                [
                    "session",
                    "start",
                    "--agent-id",
                    "claude-code",
                    "--auto-end-stale",
                    "24h",
                    "--json",
                ],
            )
        assert result.exit_code == 0, result.output
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert any("auto-end-stale truncated" in r.getMessage() for r in warnings), (
            f"expected truncation warning, got: {[r.getMessage() for r in warnings]}"
        )
        # Cap is also forwarded to the storage layer so it actually limits work.
        comp.storage.find_stale_active_sessions.assert_awaited_once()
        kwargs = comp.storage.find_stale_active_sessions.await_args.kwargs
        assert kwargs.get("limit") == cap


class TestDeriveSessionNamespace:
    """``_derive_session_namespace`` resolves the namespace stored on a
    CLI-created session row.

    Pinned as a table because #1875 replaced the inline
    ``agent_id != "default"`` literal with the shared
    ``normalize_bound_agent_id`` chokepoint — the refactor must be
    behaviour-preserving here. The CLI is a fresh process per invocation
    and binds no runtime agent, so only the row namespace is at stake.
    """

    @pytest.mark.parametrize(
        ("agent_id", "namespace", "expected"),
        [
            ("default", None, "default"),
            ("planner", None, "agent-runtime:planner"),
            ("default", "custom", "custom"),
            ("planner", "custom", "custom"),
            # Exact-match sentinel: "Default" is an ordinary agent id.
            ("Default", None, "agent-runtime:Default"),
        ],
    )
    def test_derivation_table(self, agent_id, namespace, expected):
        from memtomem.cli.session_cmd import _derive_session_namespace

        assert _derive_session_namespace(agent_id, namespace) == expected

    def test_malformed_agent_id_still_raises(self):
        """The normalization runs ``validate_agent_id`` first, so a
        hostile shape cannot slip through the derivation seam."""
        from memtomem.cli.session_cmd import _derive_session_namespace
        from memtomem.constants import InvalidNameError

        with pytest.raises(InvalidNameError):
            _derive_session_namespace("foo:bar", None)
