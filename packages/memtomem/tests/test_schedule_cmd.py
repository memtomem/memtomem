"""Tests for ``mm schedule`` CLI (P2 cron Phase A.4)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.search.dedup import DedupCoverage, DedupScanner


def _patched_cli_components(comp):
    @asynccontextmanager
    async def fake():
        yield comp

    return fake


def _mock_components(*, schedules=None, insert_id="abc123", delete_ok=True):
    rows = list(schedules or [])
    storage = SimpleNamespace(
        schedule_insert=AsyncMock(return_value=insert_id),
        schedule_list_all=AsyncMock(return_value=rows),
        schedule_delete=AsyncMock(return_value=delete_ok),
    )
    return SimpleNamespace(storage=storage, config=SimpleNamespace(scheduler=None))


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


class TestScheduleAdd:
    def test_help_documents_cron_fields(self, runner):
        result = runner.invoke(cli, ["schedule", "add", "--help"])
        assert result.exit_code == 0, result.output
        help_text = " ".join(result.output.split())
        assert "Cron expression in UTC" in help_text
        assert "standard 5 fields" in help_text
        assert "6th field (seconds)" in help_text
        assert "7th field (year)" in help_text
        assert "installed croniter" in help_text

    def test_happy_path(self, runner, monkeypatch):
        comp = _mock_components(insert_id="sch-001")
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(
            cli, ["schedule", "add", "--cron", "0 3 * * 0", "--job", "compaction"]
        )
        assert result.exit_code == 0, result.output
        assert "sch-001" in result.output
        comp.storage.schedule_insert.assert_awaited_once_with("0 3 * * 0", "compaction", {})

    def test_invalid_cron_rejected(self, runner, monkeypatch):
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(
            cli, ["schedule", "add", "--cron", "not a cron", "--job", "compaction"]
        )
        assert result.exit_code != 0
        assert "invalid cron" in result.output.lower()
        comp.storage.schedule_insert.assert_not_awaited()

    def test_date_that_never_occurs_rejected(self, runner, monkeypatch):
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(
            cli, ["schedule", "add", "--cron", "0 0 30 2 *", "--job", "compaction"]
        )
        assert result.exit_code != 0
        assert "invalid cron expression: '0 0 30 2 *' matches no date" in result.output
        comp.storage.schedule_insert.assert_not_awaited()

    def test_unknown_job_rejected(self, runner):
        # click.Choice rejects pre-bootstrap, so no monkeypatch needed.
        result = runner.invoke(
            cli, ["schedule", "add", "--cron", "* * * * *", "--job", "no_such_job"]
        )
        assert result.exit_code != 0
        assert "no_such_job" in result.output or "Invalid value" in result.output

    def test_invalid_params_json_rejected(self, runner, monkeypatch):
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(
            cli,
            [
                "schedule",
                "add",
                "--cron",
                "* * * * *",
                "--job",
                "importance_decay",
                "--params",
                "{not-json",
            ],
        )
        assert result.exit_code != 0
        comp.storage.schedule_insert.assert_not_awaited()

    def _add(self, runner, monkeypatch, job, params_json):
        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(
            cli, ["schedule", "add", "--cron", "* * * * *", "--job", job, "--params", params_json]
        )
        return comp, result

    def test_unknown_param_key_rejected(self, runner, monkeypatch):
        # A typo used to be stored and ignored, so every run used limit=50.
        comp, result = self._add(runner, monkeypatch, "dedup_scan", '{"limt": 20}')
        assert result.exit_code != 0
        assert (
            "Error: invalid params: unknown params for dedup_scan: 'limt' "
            "(allowed: limit, max_scan, threshold)"
        ) in result.output.splitlines()
        comp.storage.schedule_insert.assert_not_awaited()

    def test_any_key_rejected_for_a_job_without_params(self, runner, monkeypatch):
        comp, result = self._add(runner, monkeypatch, "compaction", '{"x": 1}')
        assert result.exit_code != 0
        assert (
            "Error: invalid params: unknown params for compaction: 'x' (allowed: none)"
        ) in result.output.splitlines()
        comp.storage.schedule_insert.assert_not_awaited()

    def test_known_param_key_still_registered(self, runner, monkeypatch):
        comp, result = self._add(runner, monkeypatch, "dedup_scan", '{"limit": 20}')
        assert result.exit_code == 0, result.output
        comp.storage.schedule_insert.assert_awaited_once_with(
            "* * * * *", "dedup_scan", {"limit": 20}
        )

    def test_job_choices_follow_registry_dynamically(self, runner, monkeypatch):
        """#3439: --job choices reflect JOB_KINDS dynamically at runtime."""
        from unittest.mock import patch
        from pydantic import BaseModel
        from memtomem.scheduler.jobs import JobSpec

        comp = _mock_components()
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        class _CustomParams(BaseModel):
            pass

        spec = JobSpec("custom_job", "custom job test", _CustomParams, AsyncMock())
        with patch.dict("memtomem.scheduler.jobs.JOB_KINDS", {"custom_job": spec}, clear=True):
            res_custom = runner.invoke(
                cli, ["schedule", "add", "--cron", "* * * * *", "--job", "custom_job"]
            )
            assert res_custom.exit_code == 0, res_custom.output
            res_rejected = runner.invoke(
                cli, ["schedule", "add", "--cron", "* * * * *", "--job", "dedup_scan"]
            )
            assert res_rejected.exit_code != 0
            assert "Invalid value for '--job'" in res_rejected.output

        res_standard = runner.invoke(
            cli,
            [
                "schedule",
                "add",
                "--cron",
                "* * * * *",
                "--job",
                "dedup_scan",
                "--params",
                '{"limit": 20}',
            ],
        )
        assert res_standard.exit_code == 0, res_standard.output


class TestStoredUnknownKeyStillRuns:
    """A row stored before registration refused unknown keys keeps running."""

    def test_cli_run_now_ignores_the_stored_key(self, runner, components, monkeypatch):
        coverage = DedupCoverage(
            pool=0, eligible=0, near_search_enabled=False, probed=0, without_vector=0
        )
        scan = AsyncMock(return_value=([], coverage))
        monkeypatch.setattr(DedupScanner, "scan_with_coverage", scan)
        monkeypatch.setattr(
            "memtomem.cli._bootstrap.cli_components", _patched_cli_components(components)
        )
        # Inserted directly: registration would now refuse this row.
        sid = asyncio.run(
            components.storage.schedule_insert("* * * * *", "dedup_scan", {"limt": 20})
        )

        result = runner.invoke(cli, ["schedule", "run-now", sid])

        assert result.exit_code == 0, result.output
        scan.assert_awaited_once_with(threshold=0.92, limit=50, max_scan=500, after=None)
        sched = asyncio.run(components.storage.schedule_get(sid))
        assert sched["last_run_status"] == "ok"
        assert sched["params"] == {"limt": 20}


class TestScheduleList:
    def test_empty(self, runner, monkeypatch):
        comp = _mock_components(schedules=[])
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["schedule", "list"])
        assert result.exit_code == 0
        assert "No schedules" in result.output

    def test_json_output(self, runner, monkeypatch):
        rows = [
            {
                "id": "s1",
                "cron_expr": "0 3 * * 0",
                "job_kind": "compaction",
                "params": {},
                "enabled": True,
                "created_at": "2026-04-28T00:00:00+00:00",
                "last_run_at": None,
                "last_run_status": None,
                "last_run_error": None,
            }
        ]
        comp = _mock_components(schedules=rows)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["schedule", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data[0]["id"] == "s1"


class TestScheduleDelete:
    def test_happy_path(self, runner, monkeypatch):
        comp = _mock_components(delete_ok=True)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["schedule", "delete", "s1"])
        assert result.exit_code == 0
        comp.storage.schedule_delete.assert_awaited_once_with("s1")

    def test_not_found(self, runner, monkeypatch):
        comp = _mock_components(delete_ok=False)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["schedule", "delete", "nope"])
        assert result.exit_code != 0
        assert "not found" in result.output.lower()


class TestScheduleCliIntegration:
    """End-to-end CLI ↔ real SQLite storage smoke (per
    ``feedback_mocked_storage_hides_sql_bugs``)."""

    def test_add_list_delete_roundtrip(self, runner, components, monkeypatch):
        monkeypatch.setattr(
            "memtomem.cli._bootstrap.cli_components", _patched_cli_components(components)
        )

        added = runner.invoke(
            cli, ["schedule", "add", "--cron", "0 3 * * 0", "--job", "compaction"]
        )
        assert added.exit_code == 0, added.output
        sched_id = added.output.strip().split()[1]

        listed = runner.invoke(cli, ["schedule", "list", "--json"])
        assert listed.exit_code == 0
        rows = json.loads(listed.output)
        assert any(r["id"] == sched_id and r["job_kind"] == "compaction" for r in rows)

        deleted = runner.invoke(cli, ["schedule", "delete", sched_id])
        assert deleted.exit_code == 0

        after = runner.invoke(cli, ["schedule", "list", "--json"])
        assert all(r["id"] != sched_id for r in json.loads(after.output))
