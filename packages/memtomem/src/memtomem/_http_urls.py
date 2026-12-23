"""Keep a configured URL out of logs and error text.

A provider or webhook URL can hold a credential: in its user info, in its query, or,
for a service that hands out a secret address, in its path. httpx writes the whole URL
in two places that reach a terminal, a log file or a tool's reply: the line it logs for
every request, and the message of ``HTTPStatusError``. Both are handled where they are
made, so no reader has to clean the text afterwards.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from memtomem.inference_endpoints import origin_of

if TYPE_CHECKING:
    import httpx


def raise_for_status(response: httpx.Response) -> None:
    """``response.raise_for_status()``, with an error that names only the origin."""
    import httpx

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise httpx.HTTPStatusError(
            f"HTTP {exc.response.status_code} {exc.response.reason_phrase} "
            f"from {origin_of(str(exc.request.url))}",
            request=exc.request,
            response=exc.response,
        ) from None


def check_headers(headers: dict[str, str]) -> dict[str, str]:
    """*headers*, unless one cannot be sent. httpx's own error quotes the value.

    The usual case is an API key copied with its line break.
    """
    import httpx

    for name, value in headers.items():
        if value != value.strip() or not value.isascii() or not value.isprintable():
            raise httpx.LocalProtocolError(
                f"The {name} header cannot be sent: the configured API key has a line break, "
                "a space at an end, or a character outside ASCII"
            )
    return headers


def open_client(**options: Any) -> httpx.AsyncClient:
    """``httpx.AsyncClient(**options)``, with errors that do not quote what they reject."""
    import httpx

    check_headers(options.get("headers") or {})
    try:
        return httpx.AsyncClient(**options)
    except httpx.InvalidURL:
        # A transport error, which the callers handle; ``InvalidURL`` is not one.
        raise httpx.UnsupportedProtocol("The configured base_url is not a valid URL") from None


class _OriginOnly(logging.Filter):
    """Replaces the URL in httpx's request line with its origin."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                origin_of(str(arg)) if type(arg).__module__.startswith("httpx") else arg
                for arg in record.args
            )
        return True


def log_request_origins_only() -> None:
    """Make httpx log ``POST https://host`` instead of the whole URL, in this process.

    For memtomem's own processes. A program that uses memtomem as a library owns its
    logging, and its other requests go through the same logger.
    """
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _OriginOnly) for f in logger.filters):
        logger.addFilter(_OriginOnly())
