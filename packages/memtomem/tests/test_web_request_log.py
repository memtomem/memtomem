"""Pins for ``RequestLogMiddleware``: request IDs, outcome records, and what they leave out."""

from __future__ import annotations

import logging
import re

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from memtomem.web.app import create_app
from memtomem.web.middleware import request_log
from memtomem.web.middleware.request_log import RequestLogMiddleware

from .helpers import isolate_config_paths

_LOGGER = "memtomem.web.middleware.request_log"
_RECORD_RE = re.compile(
    r"web\.request id=(?P<id>\S+) method=(?P<method>\S+) route=(?P<route>\S+) "
    r"status=(?P<status>\d+) duration_ms=(?P<ms>[\d.]+)(?P<rest>.*)"
)


def _build_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestLogMiddleware)

    @app.get("/api/items/{item_id}")
    async def item(item_id: str, request: Request) -> dict[str, str]:
        return {"item": item_id, "seen_id": request.state.request_id}

    @app.get("/api/missing")
    async def missing() -> dict[str, str]:
        raise HTTPException(status_code=404, detail="nope")

    @app.get("/api/boom")
    async def boom() -> dict[str, str]:
        raise RuntimeError("boom")

    @app.get("/static-ish")
    async def not_api() -> dict[str, str]:
        return {"ok": "yes"}

    return app


def _records(caplog: pytest.LogCaptureFixture) -> list[tuple[int, re.Match[str]]]:
    out = []
    for rec in caplog.records:
        if rec.name != _LOGGER:
            continue
        m = _RECORD_RE.fullmatch(rec.getMessage())
        assert m is not None, rec.getMessage()
        out.append((rec.levelno, m))
    return out


def test_api_response_carries_id_that_matches_state_and_log(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    client = TestClient(_build_app())

    res = client.get("/api/items/secret-note-name?q=private+search+terms")

    assert res.status_code == 200
    rid = res.headers["x-request-id"]
    assert re.fullmatch(r"[0-9a-f]{16}", rid)
    assert res.json()["seen_id"] == rid
    [(level, m)] = _records(caplog)
    assert level == logging.DEBUG
    assert m["id"] == rid
    assert m["method"] == "GET"
    assert m["route"] == "/api/items/{item_id}"
    assert m["status"] == "200"
    assert m["rest"] == ""


def test_record_leaves_out_raw_path_query_and_params(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    TestClient(_build_app()).get("/api/items/secret-note-name?q=private+search+terms")

    text = "\n".join(r.getMessage() for r in caplog.records if r.name == _LOGGER)
    assert "secret-note-name" not in text
    assert "private" not in text


def test_client_error_logs_at_info(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = TestClient(_build_app()).get("/api/missing")

    assert res.status_code == 404
    [(level, m)] = _records(caplog)
    assert level == logging.INFO
    assert m["status"] == "404"
    assert m["id"] == res.headers["x-request-id"]


def test_unmatched_api_path_logs_placeholder_not_raw_path(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = TestClient(_build_app()).get("/api/does/not/exist/private-name")

    assert res.status_code == 404
    [(_, m)] = _records(caplog)
    assert m["route"] == "<unmatched>"


def test_escaped_exception_logs_warning_as_500(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = TestClient(_build_app(), raise_server_exceptions=False).get("/api/boom")

    assert res.status_code == 500
    [(level, m)] = _records(caplog)
    assert level == logging.WARNING
    assert m["status"] == "500"
    assert "error=unhandled" in m["rest"]


def test_slow_request_logs_warning(caplog, monkeypatch):
    monkeypatch.setattr(request_log, "SLOW_REQUEST_MS", 0.0)
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    TestClient(_build_app()).get("/api/items/x")

    [(level, m)] = _records(caplog)
    assert level == logging.WARNING
    assert "slow=true" in m["rest"]


def test_well_formed_client_id_is_adopted():
    res = TestClient(_build_app()).get("/api/items/x", headers={"X-Request-ID": "client-abc_12345"})

    assert res.headers["x-request-id"] == "client-abc_12345"
    assert res.json()["seen_id"] == "client-abc_12345"


@pytest.mark.parametrize(
    "bad",
    ["short", "has space in it", "x" * 65, "inject=1 status=200", "dots.are.out"],
)
def test_malformed_client_id_is_replaced(bad):
    res = TestClient(_build_app()).get("/api/items/x", headers={"X-Request-ID": bad})

    rid = res.headers["x-request-id"]
    assert rid != bad
    assert re.fullmatch(r"[0-9a-f]{16}", rid)


def test_non_api_paths_are_untouched(caplog):
    caplog.set_level(logging.DEBUG, logger=_LOGGER)
    res = TestClient(_build_app()).get("/static-ish")

    assert res.status_code == 200
    assert "x-request-id" not in res.headers
    assert _records(caplog) == []


def test_routine_success_is_silent_at_info(caplog):
    caplog.set_level(logging.INFO, logger=_LOGGER)
    TestClient(_build_app()).get("/api/items/x")

    assert _records(caplog) == []


async def test_production_500_body_and_header_carry_the_logged_id(
    monkeypatch, tmp_path_factory, caplog
):
    """The real app's generic handler echoes the ID the middleware logged."""
    isolate_config_paths(monkeypatch, tmp_path_factory.mktemp("memtomem-home"))
    app = create_app(lifespan=None, mode="prod")

    async def _boom() -> dict[str, str]:
        raise RuntimeError("kaboom")

    # Ahead of the app's ``/api/{path:path}`` catch-all.
    app.add_api_route("/api/__test_boom", _boom, methods=["GET"])
    app.router.routes.insert(0, app.router.routes.pop())

    caplog.set_level(logging.DEBUG)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
        res = await c.get("/api/__test_boom")

    assert res.status_code == 500
    rid = res.headers["x-request-id"]
    assert res.json() == {"detail": "Internal server error", "request_id": rid}
    assert any(
        r.name == "memtomem.web.app" and f"request_id={rid}" in r.getMessage()
        for r in caplog.records
    )
    [(_, m)] = _records(caplog)
    assert m["id"] == rid
    assert m["route"] == "/api/__test_boom"
