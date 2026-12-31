"""Memory lifecycle webhook manager."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
from typing import TYPE_CHECKING

from memtomem.egress_policy import blocked_address_reason

if TYPE_CHECKING:
    from httpx import AsyncClient

    from memtomem.config import WebhookConfig
    from memtomem.server.webhook_egress import Resolver

logger = logging.getLogger(__name__)


def webhook_error_cb(task: asyncio.Task) -> None:
    """Log errors from fire-and-forget webhook tasks."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc:
        logger.warning("Webhook fire failed: %s", exc)


def _has_unmatched_bracket(host_lower: str) -> bool:
    """True when httpx percent-encoded an unmatched ``[`` or ``]`` in the host."""
    return "%5b" in host_lower or "%5d" in host_lower


def _validate_webhook_url(url: str, *, enforce_host_policy: bool = True) -> str | None:
    """Return an error message if the URL is unsafe, or None if valid.

    Scheme and syntax are always checked. The host policy — local-only
    hostnames and IP literals the egress policy refuses — is the startup
    fast path of the same policy ``EgressBackend`` enforces at connect time;
    ``allow_private_hosts`` turns it off here as there.

    Parsed with httpx, the parser the request and the proxy transport go
    through. ``urlparse`` is looser: it drops a leading space, and a proxy
    URL so padded then fails when the client is built, in an error that
    quotes the URL with its user info.
    """
    import httpx

    if url != url.strip():
        # httpx reads a leading space as part of a URL with no scheme or
        # host, and keeps a trailing one in the path.
        return "malformed URL: leading or trailing whitespace"
    try:
        parsed = httpx.URL(url)
    except UnicodeError:
        return "malformed URL"
    except httpx.InvalidURL:
        # A URL that parses once its port is left out failed on its port
        # alone. Not httpx's own text (it quotes what it rejected) and no
        # host name (a password with ``#`` ends the authority early, making
        # the user name parse as the host).
        try:
            hostname = httpx.URL(url, port=None).raw_host.decode("ascii", errors="replace")
        except (httpx.InvalidURL, UnicodeError):
            return "malformed URL"
        if not hostname or _has_unmatched_bracket(hostname.lower()):
            return "malformed URL"
        return "malformed URL: invalid port"
    if parsed.scheme not in ("http", "https"):
        # Not quoted: ``user:password@host`` parses with the user as its scheme.
        return "unsupported scheme (must be http or https)"
    # The ASCII (punycode) form httpx connects to: ``URL.host`` decodes IDNA
    # and raises on a malformed label. A scoped IPv6 address with a non-ASCII
    # zone name still raises ``UnicodeError`` from ``raw_host``.
    try:
        raw_host = parsed.raw_host
    except UnicodeError:
        return "malformed URL"
    hostname = raw_host.decode("ascii", errors="replace")
    host_lower = hostname.lower().rstrip(".")
    if not host_lower:
        return "malformed URL: missing hostname"
    if _has_unmatched_bracket(host_lower):
        return "malformed URL"
    port = parsed.port
    if port is not None and not 0 <= port <= 65535:
        # httpx keeps any integer; the socket cannot take this one.
        return "malformed URL: invalid port"
    if not enforce_host_policy:
        return None
    if host_lower == "localhost" or host_lower.endswith((".localhost", ".local", ".internal")):
        return f"private/reserved host '{hostname}' not allowed"
    try:
        addr = ipaddress.ip_address(hostname)
    except ValueError:
        return None  # a DNS name: classified when it resolves, at connect time
    reason = blocked_address_reason(addr)
    if reason is not None:
        return f"private/reserved IP '{hostname}' not allowed ({reason})"
    return None


def _validate_proxy_url(url: str) -> str | None:
    """Return an error message if the proxy URL cannot be used, or None."""
    err = _validate_webhook_url(url, enforce_host_policy=False)
    return None if err is None else f"proxy: {err}"


class WebhookManager:
    """Fires HTTP webhooks on memory lifecycle events."""

    def __init__(self, config: WebhookConfig, *, resolver: Resolver | None = None):
        self._config = config
        self._client: AsyncClient | None = None
        self._pending_tasks: set[asyncio.Task] = set()
        self._closed = False
        # Tests inject a resolver; production uses the backend's default.
        self._resolver = resolver
        # A refused resolution is a configuration problem, not a transient
        # one: the first refusal warns, later ones go to debug.
        self._egress_refused_logged = False
        if config.url:
            # With a proxy, the proxy connects to the receiver and the address
            # policy is its to enforce (``build_transport``), so the startup
            # host check would refuse what the delivery path then allows.
            err = _validate_webhook_url(
                config.url,
                enforce_host_policy=not (config.allow_private_hosts or config.proxy),
            )
            if err is None and config.proxy:
                err = _validate_proxy_url(config.proxy)
            if err:
                logger.warning("Webhook URL rejected: %s — webhooks disabled", err)
                self._config = config.model_copy(update={"enabled": False})

    def _get_client(self) -> AsyncClient:
        if self._client is None:
            import httpx

            from memtomem.server.webhook_egress import build_transport

            try:
                transport = build_transport(self._config, resolver=self._resolver)
                self._client = httpx.AsyncClient(
                    transport=transport, timeout=self._config.timeout_seconds
                )
            except Exception as exc:
                # The text of what httpx refused quotes it, a proxy URL with
                # its user info, and ``webhook_error_cb`` writes it to the log.
                raise RuntimeError(
                    f"the webhook HTTP client could not be built ({type(exc).__name__})"
                ) from None
        return self._client

    async def fire(self, event: str, payload: dict) -> None:
        """Fire webhook if enabled and event is in the configured list."""
        if self._closed:
            # The lifespan closes webhooks before storage teardown, so a fire
            # arriving after that would spawn a task nothing tracks or cancels
            # and rebuild an ``AsyncClient`` nobody closes (#2185).
            logger.debug("Webhook manager closed; dropping %s event", event)
            return
        if not self._config.enabled or not self._config.url:
            return
        if event not in self._config.events:
            return

        body = json.dumps({"event": event, "data": payload}, default=str)
        headers = {"Content-Type": "application/json"}

        if self._config.secret:
            sig = hmac.new(
                self._config.secret.encode(),
                body.encode(),
                hashlib.sha256,
            ).hexdigest()
            headers["X-Webhook-Signature"] = f"sha256={sig}"

        task = asyncio.create_task(
            self._send_with_retry(body, headers), name=f"memtomem-webhook-{event}"
        )
        self._pending_tasks.add(task)
        task.add_done_callback(webhook_error_cb)
        task.add_done_callback(self._pending_tasks.discard)

    async def _send_with_retry(self, body: str, headers: dict, attempts: int = 3) -> None:
        client = self._get_client()
        for attempt in range(attempts):
            try:
                resp = await client.post(self._config.url, content=body, headers=headers)
                if resp.status_code < 400:
                    return
                logger.warning(
                    "Webhook returned %d (attempt %d/%d)", resp.status_code, attempt + 1, attempts
                )
            except Exception as exc:
                from memtomem.server.webhook_egress import egress_refusal

                refused = egress_refusal(exc)
                if refused is not None:
                    # Retrying would re-resolve the same name; the manager
                    # stays enabled so a corrected answer delivers next time.
                    level = logging.DEBUG if self._egress_refused_logged else logging.WARNING
                    self._egress_refused_logged = True
                    logger.log(level, "Webhook not delivered: %s", refused)
                    return
                logger.debug("Webhook failed (attempt %d/%d): %s", attempt + 1, attempts, exc)
            if attempt < attempts - 1:
                await asyncio.sleep(1.0 * (attempt + 1))

    async def close(self) -> None:
        self._closed = True
        if self._pending_tasks:
            for task in self._pending_tasks:
                task.cancel()
            await asyncio.gather(*self._pending_tasks, return_exceptions=True)
            self._pending_tasks.clear()
        if self._client:
            await self._client.aclose()
            self._client = None
