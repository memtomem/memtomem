"""Browser error reports from the Web UI, written to the local server log.

The SPA posts uncaught script errors, unhandled promise rejections and
``/api`` 5xx answers here, so a problem a user only saw as a toast (or did not
see at all) leaves a trace next to the server's own records. A 5xx report
carries the ``request_id`` the server returned, which matches the
``web.request`` record and the traceback written for that request.

This is a local log sink, not telemetry: the report goes to the same
``mm web`` process that served the page, through the same CSRF / Origin / Host
guard as every other ``/api`` write, and nothing is forwarded anywhere.

What a record keeps is narrowed before it is logged:

* fields are length-capped by the schema (the SPA truncates before sending);
* query strings and fragments are cut from ``/api/…`` URLs, so a search
  query in a failed ``/api/search?q=…`` does not reach the log;
* the user's home directory is replaced with ``~``;
* secret-shaped spans (the same patterns the write guard uses) are masked;
* free text is logged with ``%r``, so a newline cannot forge a second record.

Reports are rate-limited per server process; the excess is dropped and the
drop is logged once per window.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from memtomem import privacy

logger = logging.getLogger(__name__)

router = APIRouter(tags=["system"])

#: At most this many reports are logged per ``RATE_WINDOW_S`` per process.
RATE_LIMIT = 30
RATE_WINDOW_S = 60.0

_MASK = "<redacted>"
# An ``/api/…`` URL or path keeps its path and loses its query and fragment
# (``/api/search?q=…``). Static asset URLs keep theirs: ``app.js?v=247:10:3``
# in a stack frame carries the line and column, and the cache key is no secret.
_URL_QUERY_RE = re.compile(
    r"((?:[a-z][a-z0-9+.-]*://[^\s/?#()'\"<>]*)?/api/[^\s?#()'\"<>]*)"  # [origin]/api/path
    r"[?#][^\s()'\"<>]*",  # query and/or fragment: dropped
    re.I,
)


class ClientErrorReport(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["error", "unhandledrejection", "api"]
    message: str = Field(default="", max_length=1000)
    source: str | None = Field(default=None, max_length=300)
    line: int | None = Field(default=None, ge=0, le=10_000_000)
    column: int | None = Field(default=None, ge=0, le=10_000_000)
    stack: str | None = Field(default=None, max_length=4000)
    api_path: str | None = Field(default=None, max_length=300)
    status: int | None = Field(default=None, ge=0, le=599)
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")
    view: str | None = Field(default=None, max_length=40, pattern=r"^[A-Za-z0-9_-]*$")


def sanitize(text: str | None) -> str | None:
    """Narrow one free-text field to what may be written to the log."""
    if text is None:
        return None
    text = _URL_QUERY_RE.sub(r"\1", text)
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    hits = privacy.scan(text)
    if hits:
        # Mask right to left so earlier spans keep their offsets.
        for hit in sorted(hits, key=lambda h: h.span[0], reverse=True):
            start, end = hit.span
            text = text[:start] + _MASK + text[end:]
    return text


class _RateLimiter:
    def __init__(self) -> None:
        self._seen: deque[float] = deque()
        self._dropped = 0

    def allow(self, now: float) -> bool:
        while self._seen and now - self._seen[0] >= RATE_WINDOW_S:
            self._seen.popleft()
        if len(self._seen) >= RATE_LIMIT:
            self._dropped += 1
            if self._dropped == 1:
                logger.warning(
                    "web.client_error.suppressed limit=%d window_s=%d",
                    RATE_LIMIT,
                    int(RATE_WINDOW_S),
                )
            return False
        if self._dropped:
            logger.warning("web.client_error.resumed dropped=%d", self._dropped)
            self._dropped = 0
        self._seen.append(now)
        return True


def _limiter(request: Request) -> _RateLimiter:
    limiter = getattr(request.app.state, "client_error_limiter", None)
    if limiter is None:
        limiter = _RateLimiter()
        request.app.state.client_error_limiter = limiter
    return limiter


@router.post("/client-errors", status_code=204)
async def report_client_error(report: ClientErrorReport, request: Request) -> Response:
    """Write one sanitized browser error report to the server log."""
    if _limiter(request).allow(time.monotonic()):
        logger.warning(
            "web.client_error kind=%s view=%s api_path=%r status=%s request_id=%s "
            "source=%r line=%s column=%s message=%r stack=%r",
            report.kind,
            report.view or "-",
            sanitize(report.api_path),
            report.status if report.status is not None else "-",
            report.request_id or "-",
            sanitize(report.source),
            report.line if report.line is not None else "-",
            report.column if report.column is not None else "-",
            sanitize(report.message),
            sanitize(report.stack),
        )
    return Response(status_code=204)
