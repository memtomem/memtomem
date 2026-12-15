"""Webhook delivery transport that enforces the egress policy where the
socket opens (#2728).

Builds on :mod:`memtomem.egress_transport` with webhook-specific refusal
wording and proxy / private-host policy selection.
"""

from __future__ import annotations

import httpx

from memtomem.config import WebhookConfig
from memtomem.egress_transport import (
    HAPPY_EYEBALLS_DELAY,
    EgressRefused,
    Resolver,
    egress_refusal,
)
from memtomem.egress_transport import EgressBackend as _BaseEgressBackend
from memtomem.egress_transport import EgressTransport as _BaseEgressTransport

__all__ = [
    "HAPPY_EYEBALLS_DELAY",
    "EgressBackend",
    "EgressTransport",
    "Resolver",
    "WebhookEgressRefused",
    "build_transport",
    "egress_refusal",
]


class WebhookEgressRefused(EgressRefused):
    """The webhook host resolved to an address the policy refuses."""

    def __init__(self, host: str, address: str, reason: str) -> None:
        super().__init__(
            host,
            address,
            reason,
            message=f"webhook host {host!r} resolves to {address} ({reason}); not delivered",
        )


class EgressBackend(_BaseEgressBackend):
    """Webhook-specific ``EgressBackend`` raising :class:`WebhookEgressRefused`."""

    def __init__(self, resolver: Resolver | None = None) -> None:
        super().__init__(resolver, refusal_cls=WebhookEgressRefused)


class EgressTransport(_BaseEgressTransport):
    """Webhook-specific ``EgressTransport`` raising :class:`WebhookEgressRefused`."""

    def __init__(self, *, resolver: Resolver | None = None) -> None:
        super().__init__(resolver=resolver, refusal_cls=WebhookEgressRefused)


def build_transport(
    config: WebhookConfig, *, resolver: Resolver | None = None
) -> httpx.AsyncBaseTransport:
    """The transport the manager delivers through, by policy.

    Every branch passes an explicit transport to ``httpx.AsyncClient``, which
    turns off httpx's environment-proxy discovery: webhooks never pick up an
    ambient ``HTTP(S)_PROXY``. A proxy is configured, not inherited.

    - ``proxy`` set: operator-trusted mode. The proxy resolves and connects,
      so destination policy is its job; the proxy's own address is not
      classified (corporate proxies live on private ranges).
    - ``allow_private_hosts``: a receiver on this machine or LAN; no address
      policy.
    - otherwise: resolve → classify → race → connect, direct only.
    """
    if config.proxy:
        return httpx.AsyncHTTPTransport(
            verify=httpx.create_ssl_context(trust_env=True), proxy=config.proxy
        )
    if config.allow_private_hosts:
        return httpx.AsyncHTTPTransport(verify=httpx.create_ssl_context(trust_env=True))
    return EgressTransport(resolver=resolver)
