"""Pins for ``POST /api/client-errors``: a local log sink for browser errors."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.web.app import create_app
from memtomem.web.routes import client_errors
from memtomem.web.routes.client_errors import sanitize

from .helpers import isolate_config_paths

_LOGGER = "memtomem.web.routes.client_errors"
_ORIGIN = "http://127.0.0.1"


@pytest.fixture
def app(monkeypatch, tmp_path_factory):
    isolate_config_paths(monkeypatch, tmp_path_factory.mktemp("memtomem-home"))
    application = create_app(lifespan=None, mode="prod")
    # The suite runs observe-only by default; these pins need the real gate.
    application.state.csrf_enforce = True
    return application


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url=_ORIGIN) as c:
        yield c


def _headers(app) -> dict[str, str]:
    return {"X-Memtomem-CSRF": app.state.csrf_token, "Origin": _ORIGIN}


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == _LOGGER]


async def test_report_is_logged_as_one_warning_and_answered_204(app, client, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = await client.post(
        "/api/client-errors",
        headers=_headers(app),
        json={
            "kind": "api",
            "message": "Internal server error",
            "api_path": "/api/stats",
            "status": 500,
            "request_id": "0123456789abcdef",
            "view": "home",
        },
    )

    assert res.status_code == 204
    assert res.content == b""
    [line] = _lines(caplog)
    assert line.startswith("web.client_error kind=api view=home api_path='/api/stats' ")
    assert "status=500 request_id=0123456789abcdef" in line
    assert [r.levelno for r in caplog.records if r.name == _LOGGER] == [logging.WARNING]


async def test_report_without_csrf_token_is_refused(client, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = await client.post(
        "/api/client-errors", headers={"Origin": _ORIGIN}, json={"kind": "error"}
    )

    assert res.status_code == 403
    assert _lines(caplog) == []


async def test_report_from_another_origin_is_refused(app, client, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = await client.post(
        "/api/client-errors",
        headers={"X-Memtomem-CSRF": app.state.csrf_token, "Origin": "http://evil.example"},
        json={"kind": "error"},
    )

    assert res.status_code == 403
    assert _lines(caplog) == []


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "telemetry"},
        {"kind": "error", "message": "x" * 1001},
        {"kind": "error", "stack": "x" * 4001},
        {"kind": "error", "request_id": "has space in it"},
        {"kind": "error", "view": "a b"},
        {"kind": "error", "status": 600},
    ],
)
async def test_out_of_shape_report_is_rejected_unlogged(app, client, caplog, body):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = await client.post("/api/client-errors", headers=_headers(app), json=body)

    assert res.status_code == 422
    assert _lines(caplog) == []


async def test_newline_in_message_cannot_forge_a_second_record(app, client, caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    await client.post(
        "/api/client-errors",
        headers=_headers(app),
        json={"kind": "error", "message": "boom\nweb.client_error kind=api forged=1"},
    )

    [line] = _lines(caplog)
    assert "\n" not in line
    assert r"boom\nweb.client_error" in line


async def test_reports_past_the_rate_limit_are_dropped(app, client, caplog, monkeypatch):
    monkeypatch.setattr(client_errors, "RATE_LIMIT", 2)
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    for i in range(5):
        res = await client.post(
            "/api/client-errors", headers=_headers(app), json={"kind": "error", "message": f"e{i}"}
        )
        assert res.status_code == 204

    lines = _lines(caplog)
    assert [ln for ln in lines if ln.startswith("web.client_error kind=")] != []
    assert sum(ln.startswith("web.client_error kind=") for ln in lines) == 2
    assert sum(ln.startswith("web.client_error.suppressed") for ln in lines) == 1


def test_sanitize_cuts_query_strings_and_fragments():
    text = (
        "GET http://127.0.0.1:8080/api/search?q=my+private+query failed; "
        "at http://127.0.0.1:8080/app.js?v=247:10:3 and /api/chunks/abc#frag"
    )
    out = sanitize(text)
    assert out is not None
    assert "private" not in out
    assert "frag" not in out
    # A static asset keeps its cache key, and with it the frame's line:column.
    assert "http://127.0.0.1:8080/app.js?v=247:10:3" in out
    assert "http://127.0.0.1:8080/api/search failed" in out
    assert "/api/chunks/abc" in out


def test_sanitize_replaces_home_directory(monkeypatch):
    home = Path("/Users/someone")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # ``str(home)`` is the platform spelling (``\\Users\\someone`` on Windows), the
    # one ``sanitize`` looks for and the one a real error message would carry.
    assert sanitize(f"ENOENT {home}/notes/diary.md") == "ENOENT ~/notes/diary.md"


def test_sanitize_masks_secret_shaped_spans():
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    out = sanitize(f"token {secret} rejected")
    assert out is not None
    assert secret not in out
    assert "<redacted>" in out
    assert out.startswith("token ") and out.endswith(" rejected")


def test_sanitize_passes_none_through():
    assert sanitize(None) is None
