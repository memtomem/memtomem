"""Keep a configured URL out of logs and error text.

A provider or webhook URL can hold a credential: in its user info, in its query, or,
for a service that hands out a secret address, in its path. httpx writes the whole URL
in two places that reach a terminal, a log file or a tool's reply: the line it logs for
every request, and the message of ``HTTPStatusError``. Both are handled where they are
made, so no reader has to clean the text afterwards.
"""

from __future__ import annotations

from collections.abc import Callable
import http
import logging
from typing import TYPE_CHECKING, Any

from memtomem.inference_endpoints import (
    announce_url,
    is_plainly_written,
    origin_of,
    split_query,
)

if TYPE_CHECKING:
    import httpx

    from memtomem.inference_endpoints import Component


def _phrase(status_code: int) -> str:
    """The standard phrase for *status_code*.

    Not the one in the response: a server words its own, and may repeat the path
    it was asked for.
    """
    try:
        return http.HTTPStatus(status_code).phrase
    except ValueError:
        return ""


def raise_for_status(response: httpx.Response) -> None:
    """``response.raise_for_status()``, with an error that names only the origin."""
    import httpx

    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        shown = f"HTTP {status} {_phrase(status)}".rstrip()
        raise httpx.HTTPStatusError(
            f"{shown} from {origin_of(str(exc.request.url))}",
            request=exc.request,
            response=exc.response,
        ) from None


def check_headers(headers: dict[str, str]) -> dict[str, str]:
    """*headers*, unless one cannot be sent. httpx's own error quotes the value.

    The usual case is an API key copied with its line break.
    """
    import httpx

    for name, value in headers.items():
        # A tab inside the value can be sent; at an end it cannot, like a space.
        inner = value.replace("\t", " ")
        if value != value.strip() or not value.isascii() or not inner.isprintable():
            raise httpx.LocalProtocolError(
                f"The {name} header cannot be sent: the configured API key has a line break, "
                "a space at an end, or a character outside ASCII"
            )
    return headers


def _invalid_base_url() -> httpx.UnsupportedProtocol:
    """A transport error naming ``base_url`` without quoting it."""
    import httpx

    return httpx.UnsupportedProtocol(
        "The configured base_url is not a valid URL: it needs http:// or https:// and a host. "
        "Percent-encode @, /, ? and # in a user name or password, and @ after the host (%40)"
    )


def _require_http_origin(url: str) -> None:
    """Raise unless *url* is a plainly written http(s) URL httpx can rebuild.

    The error quotes nothing. httpx takes ``user:password@host`` for a URL whose
    scheme is the user, and the error for that scheme, at the first request,
    names it. It would send ``https://user:12/34@host`` to the host ``user``,
    the API key and the text with it. ``httpx.URL(url)`` also defers
    encoded-component length checks until ``copy_with`` or ``AsyncClient``
    rebuilds the URL, and lets ``UnicodeEncodeError`` / ``OverflowError`` escape
    on malformed hosts or surrogates.
    """
    import httpx

    try:
        parsed = httpx.URL(url)
        # Trigger the same component-length and encoding checks that resolvers
        # (``copy_with``) and ``AsyncClient._enforce_trailing_slash`` perform.
        raw_path = parsed.raw_path
        parsed.copy_with(raw_path=raw_path)
        if b"?" not in raw_path and not raw_path.endswith(b"/"):
            parsed.copy_with(raw_path=raw_path + b"/")
        usable = (
            parsed.scheme in ("http", "https") and bool(parsed.raw_host) and is_plainly_written(url)
        )
    except (httpx.InvalidURL, ValueError, OverflowError):
        usable = False
    if not usable:
        # A transport error, which the callers handle; ``InvalidURL`` is not one.
        raise _invalid_base_url() from None


def open_client(*, configured: str = "", **options: Any) -> httpx.AsyncClient:
    """``httpx.AsyncClient(**options)``, with errors that do not quote what they reject.

    *configured* is the base_url as it was written. The clients normalise it
    before they pass ``base_url``, and that can give ``https:////name/v1``, which
    has no host, one: the first part of its path.
    """
    import httpx

    check_headers(options.get("headers") or {})
    for url in (configured, options.get("base_url")):
        if url:
            _require_http_origin(str(url))
    try:
        return httpx.AsyncClient(**options)
    except (httpx.InvalidURL, ValueError):
        # Not the base_url, which passed above: a proxy from the environment, for one.
        # httpx answers ``ValueError`` for a proxy scheme it does not know, and
        # prints the proxy URL in it.
        raise httpx.UnsupportedProtocol(
            "The HTTP client could not be built: a URL in its settings, such as a proxy "
            "from the environment, is not valid"
        ) from None


def open_endpoint_client(
    component: Component,
    provider: str,
    configured: str,
    resolve: Callable[[str, str], str],
    **options: Any,
) -> httpx.AsyncClient:
    """Validate *configured*, resolve and split it, open the client, and announce if remote.

    Validating *configured* before *resolve* and :func:`split_query` ensures a
    malformed ``base_url`` fails with ``UnsupportedProtocol`` naming ``base_url``
    rather than an unhandled ``InvalidURL`` or ``UnicodeEncodeError`` from
    rebuilding the URL (and prevents falling back to an unstripped ``/v1`` URL).
    """
    import httpx

    if configured:
        _require_http_origin(configured)
    try:
        resolved = resolve(provider, configured)
        base, params = split_query(resolved)
    except (httpx.InvalidURL, ValueError, OverflowError):
        raise _invalid_base_url() from None
    client = open_client(
        configured=configured,
        base_url=base,
        params=params,
        **options,
    )
    # After the client: it refuses a URL that is no http(s) origin, and this names the host.
    announce_url(component, provider, resolved)
    return client


class _OriginOnly(logging.Filter):
    """Replaces the URL in httpx's request line with its origin.

    And the server's phrase for the status code, which ends that line, with the
    standard one.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        import httpx

        if isinstance(record.args, tuple):
            args = tuple(
                origin_of(str(arg)) if isinstance(arg, httpx.URL) else arg for arg in record.args
            )
            # Only httpx's request line: method, URL, HTTP version, status, phrase.
            request_line = isinstance(record.msg, str) and record.msg.startswith("HTTP Request:")
            if request_line and len(args) == 5 and isinstance(args[3], int):
                args = (*args[:4], _phrase(args[3]))
            record.args = args
        return True


def log_request_origins_only() -> None:
    """Make httpx log ``POST https://host`` instead of the whole URL, in this process.

    For memtomem's own processes. A program that uses memtomem as a library owns its
    logging, and its other requests go through the same logger.
    """
    logger = logging.getLogger("httpx")
    if not any(isinstance(f, _OriginOnly) for f in logger.filters):
        logger.addFilter(_OriginOnly())
