"""Which configured inference endpoints send text off the machine.

memtomem itself runs locally, but three optional components call an
inference service over HTTP: the embedding provider, the LLM provider
(``llm.enabled``) and the Cohere reranker. When that service is not on the
local machine, note text and queries leave it. This module answers "which
configured remote inference endpoints are there" for every surface that
discloses it (``mm init``, ``mem_status`` / ``mm status``, ``mm config set``,
the Web UI) and warns once per endpoint when a client first connects.

The base URL each client dials comes from the ``*_base_url`` resolvers below,
and the clients call the same resolvers, so the classification cannot drift
from what is actually dialled.

Scope, stated wherever the list is shown: this covers configured inference
endpoints only. Langfuse session tracing, webhooks, and content returned to
the connected MCP client (which the client's own model then processes) are
outside it, as are embeddings a caller computes itself and hands to the
LangGraph store.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import httpx

    from memtomem.config import EmbeddingConfig, LLMConfig, RerankConfig

logger = logging.getLogger(__name__)

OPENAI_DEFAULT_BASE_URL = "https://api.openai.com"
OLLAMA_DEFAULT_BASE_URL = "http://localhost:11434"
ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
COHERE_BASE_URL = "https://api.cohere.ai"

Component = Literal["embedding", "llm", "rerank"]

# What each component sends when it is active. Fixed phrases so every surface
# says the same thing.
SENDS: dict[Component, str] = {
    "embedding": "note text and search queries",
    "llm": "note text, queries and session notes for the enabled LLM features",
    "rerank": "search queries and the text of candidate results",
}

# Said next to every printed list, so no surface implies the list is complete.
NOT_COVERED = (
    "Not covered: Langfuse session tracing, webhooks, and content returned to "
    "the connected MCP client."
)

# Providers that never make a network call with note text.
_LOCAL_EMBEDDING_PROVIDERS = frozenset({"none", "onnx"})
_LOCAL_RERANK_PROVIDERS = frozenset({"local", "fastembed"})

# Network providers each factory builds. Anything else is classified remote:
# the factories reject unknown ids today, and a new one must not slip through
# as local before this module learns its default host.
_KNOWN_NETWORK_PROVIDERS: dict[Component, frozenset[str]] = {
    "embedding": frozenset({"ollama", "openai"}),
    "llm": frozenset({"ollama", "openai", "anthropic"}),
    "rerank": frozenset({"cohere"}),
}


@dataclass(frozen=True)
class InferenceEndpoint:
    """One configured inference endpoint of an active component."""

    component: Component
    provider: str
    host: str  # hostname[:port], or UNREADABLE; "" when the base URL has no host
    remote: bool
    sends: str

    def describe(self) -> str:
        """One line naming the component, provider, host and what is sent."""
        return f"{self.component} provider {self.provider} sends {self.sends} to {self.host}"


# ---------------------------------------------------------------------------
# Base URL resolvers — the clients call these for their httpx base_url.
# ---------------------------------------------------------------------------


def _strip_trailing_v1(url: str) -> str:
    """Drop one trailing ``/v1`` path segment from an OpenAI-compatible base URL.

    The OpenAI-compatible clients post to ``/v1/embeddings`` and
    ``/v1/chat/completions`` themselves, but OpenAI, vLLM, LM Studio and
    OpenRouter all print their base URL with ``/v1``; used as given, that
    dials ``/v1/v1/...`` and every request gets 404.

    Works on the encoded path only (``raw_path``; the decoded ``path`` would
    turn ``%2F`` into a separator), so scheme, authority, query and fragment
    are untouched, and a URL that does not end in ``/v1`` is returned as the
    same string. Only one segment goes: a server that really serves under
    ``/prefix/v1/v1/...`` is configured as ``/prefix/v1/v1``.
    """
    import httpx

    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return url
    path, sep, query = parsed.raw_path.decode("ascii").partition("?")
    trimmed = path.rstrip("/")
    if not trimmed.endswith("/v1"):
        return url
    return str(parsed.copy_with(raw_path=(trimmed[: -len("/v1")] + sep + query).encode("ascii")))


def _trim_path_slashes(url: str) -> str:
    """Drop trailing slashes from the encoded path of *url*, nothing else.

    A whole-string ``rstrip("/")`` would also eat a slash that ends a query
    value (``?key=abc/``). The query and fragment are kept verbatim, and a URL
    whose path does not end in ``/`` (or is just ``/``) comes back unchanged.
    """
    import httpx

    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return url
    path, sep, query = parsed.raw_path.decode("ascii").partition("?")
    if len(path) <= 1 or not path.endswith("/"):
        return url
    return str(parsed.copy_with(raw_path=(path.rstrip("/") + sep + query).encode("ascii")))


def embedding_base_url(provider: str, base_url: str) -> str:
    """Base URL the embedding client for *provider* dials.

    For ``openai`` trailing path slashes and then a trailing ``/v1`` are
    dropped (see :func:`_strip_trailing_v1`).
    """
    if provider.lower() == "openai":
        return _strip_trailing_v1(_trim_path_slashes(base_url or OPENAI_DEFAULT_BASE_URL))
    return base_url or OLLAMA_DEFAULT_BASE_URL


def llm_base_url(provider: str, base_url: str) -> str:
    """Base URL the LLM client for *provider* dials.

    ``LLMConfig.base_url`` defaults to Ollama's address for every provider;
    the Anthropic client swaps that default for Anthropic's API. For
    ``openai`` a trailing ``/v1`` is dropped (see :func:`_strip_trailing_v1`);
    the Ollama client uses the value as given.
    """
    provider = provider.lower()
    if provider == "anthropic" and base_url == OLLAMA_DEFAULT_BASE_URL:
        return ANTHROPIC_DEFAULT_BASE_URL
    if provider == "openai":
        return _strip_trailing_v1(base_url)
    return base_url


def split_query(url: str) -> tuple[str, httpx.QueryParams | None]:
    """Split a resolved base URL into the client's ``base_url`` and default params.

    httpx joins a request path *after* a base URL's query
    (``https://gw/openai?v=1`` + ``/v1/embeddings`` ->
    ``https://gw/openai?v=1/v1/embeddings``), so a query in the base URL would
    swallow the endpoint. The clients instead pass the query as default
    ``params``, which httpx adds to every request. A bare trailing ``?`` is
    removed too: httpx joins after it just the same.

    A URL with no ``?`` (or one httpx rejects) is returned as given with no
    params. httpx re-serialises the params with form encoding: ``flag``
    becomes ``flag=``, ``%20`` becomes ``+``, and repeated keys are grouped
    (multiplicity and per-key order kept).
    """
    import httpx

    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return url, None
    if b"?" not in parsed.raw_path:
        return url, None
    query = parsed.query.decode("ascii")
    return str(parsed.copy_with(query=None)), (httpx.QueryParams(query) if query else None)


def rerank_provider_is_local(provider: str) -> bool:
    """Whether a reranker of this provider keeps the text on the machine.

    The id is compared as the reranker factory reads it, ignoring case. An
    unknown id is not local, as everywhere in this module.
    """
    return provider.lower() in _LOCAL_RERANK_PROVIDERS


def rerank_base_url(provider: str) -> str:
    """Base URL the remote reranker dials (Cohere has no setting for it)."""
    return COHERE_BASE_URL


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


# Shown for a URL that cannot be read, or in which a credential may be where the host is read.
UNREADABLE = "an unreadable URL"

_BEFORE_AUTHORITY = re.compile(r"(?:[a-z][a-z0-9+.-]*:)?//", re.IGNORECASE)
# As ``raw_host`` gives it: a name or IPv4 address, or an IPv6 address with an optional zone.
_HOST = re.compile(r"[a-z0-9_.-]+|[0-9a-f.]*:[0-9a-f:.]*(?:%(?:25)?[a-z0-9_.-]+)?", re.IGNORECASE)


def is_plainly_written(url: str) -> bool:
    """False when what httpx takes for the host of *url* may be part of a credential.

    An unencoded ``/``, ``?`` or ``#`` in a password ends the host part early: the host of
    ``https://alice:12/34@host`` is ``alice``. The ``@`` left behind tells, and is looked
    for in the text as given, since httpx resolves ``..`` in a path. httpx also accepts
    ``https://host\\token`` and calls ``host\\token`` the host.

    For a URL httpx accepts and finds a host in.
    """
    import httpx

    after_scheme = _BEFORE_AUTHORITY.sub("", url, count=1)
    _authority, *rest = re.split(r"[/?#]", after_scheme, maxsplit=1)
    if any("@" in part for part in rest):
        return False
    return _HOST.fullmatch(httpx.URL(url).raw_host.decode("ascii", errors="replace")) is not None


def _host_of(url: str) -> tuple[str, str | None]:
    """Return (display host, bare hostname) for *url*; hostname None if absent.

    The display host is :data:`UNREADABLE` for a URL that is not plainly written. The bare
    hostname is what httpx dials all the same, for classification only.

    Parsed with httpx, the parser the clients' ``base_url`` goes through, so a
    URL another parser rejects but httpx dials (``https://api.openai.com:+443``)
    is still classified by the host it reaches. A URL httpx rejects cannot be
    dialled at all.

    The host is read from ``raw_host``, the ASCII (punycode) form httpx sends:
    ``URL.host`` decodes IDNA and raises on a malformed label such as
    ``xn--a.example``, which would take the status report down with it.
    """
    import httpx

    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, TypeError):
        return "", None
    hostname = parsed.raw_host.decode("ascii", errors="replace").lower()
    port = parsed.port
    if not hostname:
        return "", None
    if not is_plainly_written(url):
        return UNREADABLE, hostname
    shown = f"[{hostname}]" if ":" in hostname else hostname
    return (f"{shown}:{port}" if port else shown), hostname


def origin_of(url: str) -> str:
    """``scheme://host[:port]`` of *url*, or :data:`UNREADABLE` when that may hold a credential."""
    import httpx

    shown, _hostname = _host_of(url)
    if shown in ("", UNREADABLE):
        return UNREADABLE
    return f"{httpx.URL(url).scheme}://{shown}"


def is_loopback_host(hostname: str) -> bool:
    """True only for literal loopback names and addresses; no DNS lookup."""
    name = hostname.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        # Python 3.12 does not unwrap ::ffff:127.0.0.1 inside is_loopback.
        ip = ip.ipv4_mapped
    return ip.is_loopback


def classify_url(
    component: Component, provider: str, url: str, *, configured: str = ""
) -> InferenceEndpoint:
    """Classify the endpoint *component* reaches at *url*.

    *configured* is the base URL as it was written, when *url* was resolved from it. The
    resolvers rebuild the URL, and the result can look plain when the setting does not:
    ``https:////token/v1`` becomes ``https://token``.

    A base URL with no host cannot be dialled (the client fails before
    sending anything), so it is not remote. A provider id this module does
    not know is remote whatever its URL.
    """
    shown, hostname = _host_of(url)
    if shown and configured and _host_of(configured)[0] in ("", UNREADABLE):
        shown = UNREADABLE
    if provider not in _KNOWN_NETWORK_PROVIDERS[component]:
        remote = True
    else:
        remote = hostname is not None and not is_loopback_host(hostname)
    return InferenceEndpoint(
        component=component,
        provider=provider,
        host=shown,
        remote=remote,
        sends=SENDS[component],
    )


def _classify_configured(
    component: Component, provider: str, base_url: str, resolve: Callable[[str, str], str]
) -> InferenceEndpoint:
    """Classify a configured *base_url*, also one that cannot be read.

    Such a URL is listed as :data:`UNREADABLE` and remote: nothing shows it is local.
    """
    try:
        return classify_url(component, provider, resolve(provider, base_url), configured=base_url)
    except Exception:
        # Not only ``httpx.InvalidURL``: httpx also lets ``UnicodeEncodeError`` and
        # ``OverflowError`` out. One bad setting must not take the status report down.
        return InferenceEndpoint(
            component=component,
            provider=provider,
            host=UNREADABLE,
            remote=True,
            sends=SENDS[component],
        )


def describe_inference_endpoints(
    embedding: EmbeddingConfig,
    llm: LLMConfig,
    rerank: RerankConfig,
) -> list[InferenceEndpoint]:
    """Endpoints of the active components in the given (effective) config.

    Pure: no I/O, no DNS. Pass the effective config sections (file + env).
    Unknown provider ids are classified remote.
    """
    endpoints: list[InferenceEndpoint] = []

    emb_provider = embedding.provider.lower()
    if emb_provider not in _LOCAL_EMBEDDING_PROVIDERS:
        endpoints.append(
            _classify_configured("embedding", emb_provider, embedding.base_url, embedding_base_url)
        )

    if llm.enabled:
        llm_provider = llm.provider.lower()
        endpoints.append(_classify_configured("llm", llm_provider, llm.base_url, llm_base_url))

    if rerank.enabled and not rerank_provider_is_local(rerank.provider):
        rr_provider = rerank.provider.lower()
        endpoints.append(classify_url("rerank", rr_provider, rerank_base_url(rr_provider)))

    return endpoints


def remote_endpoints(
    embedding: EmbeddingConfig,
    llm: LLMConfig,
    rerank: RerankConfig,
) -> list[InferenceEndpoint]:
    """The remote subset of :func:`describe_inference_endpoints`."""
    return [ep for ep in describe_inference_endpoints(embedding, llm, rerank) if ep.remote]


# ---------------------------------------------------------------------------
# Runtime announcement
# ---------------------------------------------------------------------------

_announced: set[tuple[str, str, str]] = set()
_announced_lock = threading.Lock()


def announce_remote_endpoint(endpoint: InferenceEndpoint) -> None:
    """Warn once per process that *endpoint* sends text off the machine.

    Called by each remote-capable client when it creates its HTTP client,
    which happens immediately before its first request. The embedding and LLM
    clients call it once the client exists, since building it refuses a URL
    that is no http(s) origin. Building a provider and discarding it (a
    rejected settings change) never gets here.
    Logs go to stderr; MCP stdio uses stdout.
    """
    if not endpoint.remote:
        return
    key = (endpoint.component, endpoint.provider, endpoint.host)
    with _announced_lock:
        if key in _announced:
            return
        _announced.add(key)
    logger.warning("Remote inference: %s", endpoint.describe())


def announce_url(component: Component, provider: str, url: str) -> None:
    """Classify *url* and announce it when remote (client-side helper)."""
    announce_remote_endpoint(classify_url(component, provider, url))


def _reset_announced_for_tests() -> set[tuple[str, str, str]]:
    """Clear the dedup set and return its previous contents."""
    with _announced_lock:
        previous = set(_announced)
        _announced.clear()
    return previous


def _restore_announced_for_tests(previous: set[tuple[str, str, str]]) -> None:
    with _announced_lock:
        _announced.clear()
        _announced.update(previous)
