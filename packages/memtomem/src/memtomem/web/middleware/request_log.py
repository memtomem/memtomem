"""Per-request ID, timing and outcome log for the local Web UI's ``/api/*`` surface.

Every ``/api/*`` request gets a request ID. The ID is returned in the
``X-Request-ID`` response header, stored on ``request.state.request_id`` so
handlers (the app-wide 500 handler in particular) can echo it, and written to
one ``web.request`` log record together with the method, the matched *route
template*, the status code and the duration.

What the record deliberately leaves out: the raw path, the query string,
request and response bodies and headers. A search query, a file path in a path
parameter or a memory's text must not land in a log file because of this
middleware. The route template (``/api/chunks/{chunk_id}``) is enough to tell
which endpoint misbehaved; the request ID ties the record to whatever the
handler itself logged and to what the browser saw.

Levels are chosen so the default ``INFO`` level stays quiet for the SPA's
routine traffic, which uvicorn's access log already prints:

* fast 1xx-3xx: ``DEBUG``
* 4xx: ``INFO``
* 5xx, an exception escaping the app, or slower than ``SLOW_REQUEST_MS``:
  ``WARNING``

Nothing here leaves the machine: records go to the process's own logging
handlers only.
"""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette._utils import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

#: Requests slower than this are logged at WARNING whatever their status.
SLOW_REQUEST_MS = 1000.0

#: A client-supplied ``X-Request-ID`` is adopted only when it has this shape,
#: so a header cannot inject spaces, newlines or ``key=value`` pairs into the
#: log line. Anything else is replaced with a fresh ID.
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")

_UNMATCHED = "<unmatched>"


def _is_api(scope: Scope) -> bool:
    # Same two spellings the CSRF guard classifies: the router-relative path
    # (under a mount) and the request path itself.
    return get_route_path(scope).startswith("/api/") or scope.get("path", "").startswith("/api/")


def _incoming_id(scope: Scope) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == b"x-request-id":
            try:
                candidate = value.decode("ascii")
            except UnicodeDecodeError:
                return None
            return candidate if _CLIENT_ID_RE.fullmatch(candidate) else None
    return None


def _route_template(scope: Scope) -> str:
    route = scope.get("route")
    path = getattr(route, "path", None)
    return path if isinstance(path, str) and path else _UNMATCHED


class RequestLogMiddleware:
    """Tag ``/api/*`` requests with an ID and log one outcome record per request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_api(scope):
            await self.app(scope, receive, send)
            return

        request_id = _incoming_id(scope) or uuid.uuid4().hex[:16]
        # ``scope["state"]`` backs ``request.state``. The router mutates this
        # same scope dict, and Starlette's outermost error middleware holds it
        # too, so the 500 handler sees the ID even for an escaped exception.
        scope.setdefault("state", {})["request_id"] = request_id
        header = (b"x-request-id", request_id.encode("ascii"))

        status: int | None = None
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"
                ]
                headers.append(header)
                message = {**message, "headers": headers}
            await send(message)

        failed = False
        try:
            await self.app(scope, receive, send_with_id)
        except BaseException:
            failed = True
            raise
        finally:
            self._log(scope, request_id, status, failed, started)

    @staticmethod
    def _log(
        scope: Scope, request_id: str, status: int | None, failed: bool, started: float
    ) -> None:
        duration_ms = (time.perf_counter() - started) * 1000.0
        # An exception that escaped before a response started becomes a 500
        # in Starlette's outermost error middleware, outside this one.
        shown_status = status if status is not None else (500 if failed else 0)
        slow = duration_ms >= SLOW_REQUEST_MS
        if failed or shown_status >= 500 or slow:
            level = logging.WARNING
        elif shown_status >= 400:
            level = logging.INFO
        else:
            level = logging.DEBUG
        if not logger.isEnabledFor(level):
            return
        logger.log(
            level,
            "web.request id=%s method=%s route=%s status=%d duration_ms=%.1f%s%s",
            request_id,
            scope.get("method", "-"),
            _route_template(scope),
            shown_status,
            duration_ms,
            " slow=true" if slow else "",
            " error=unhandled" if failed else "",
        )
