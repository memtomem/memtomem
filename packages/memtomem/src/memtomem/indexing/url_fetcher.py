"""Fetch a URL and convert to markdown for indexing."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import ParseResult, urlparse

from memtomem.context._atomic import atomic_write_text
from memtomem.egress_policy import blocked_address_reason
from memtomem.privacy import enforce_write_guard
from memtomem.source_provenance import WriteTargetGuard, refuse_replace_target

if TYPE_CHECKING:
    import httpx

    from memtomem.egress_transport import Resolver

# Hosts blocked at the syntactic level — never resolved further.
_BLOCKED_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "[::1]"}

# Hard cap on body size, applied while streaming so an attacker cannot exhaust
# memory by serving a chunked response of unbounded length.
_MAX_RESPONSE_BYTES = 50 * 1024 * 1024  # 50 MB

_MAX_REDIRECTS = 5
_REQUEST_TIMEOUT = 30.0


class FetchPrivacyError(ValueError):
    """Fetched content was rejected before persistence."""


class FetchTargetRefusedError(ValueError):
    """The destination file was refused before persistence (#2488).

    ``reason`` is ``"excluded"`` when indexing skips the destination, so the
    saved page would never be searchable, ``"symlink"`` when the destination
    is a symbolic link (the exclusion check follows the link, but the atomic
    write replaces the link itself, so the two would judge different files), or
    ``"read_only"`` when it lies under a read-only index root. The three need
    different remedies, so callers must branch on all of them rather than
    treating one as the fallback.
    """

    def __init__(self, path: Path, reason: Literal["excluded", "symlink", "read_only"]) -> None:
        super().__init__(f"{reason}: {path}")
        self.path = path
        self.reason = reason


def _is_blocked_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for any IP we refuse to connect to.

    The classification is shared with webhook delivery
    (:mod:`memtomem.egress_policy`, #2728): an explicit range list plus the
    ``ipaddress`` flags, and the IPv4 an IPv6 transition address carries.
    """
    return blocked_address_reason(addr) is not None


def _check_syntax(parsed: ParseResult) -> str:
    """Validate scheme, hostname presence, port syntax, and host/IP-literal policy.

    Fast path run before connecting and on every redirect hop; DNS-level
    classification runs inside :class:`~memtomem.egress_transport.EgressBackend`
    when the socket opens (#2769).
    """
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}. Only http/https allowed.")
    if not parsed.hostname:
        raise ValueError("URL must include a hostname.")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError(f"Malformed URL: invalid port for host {parsed.hostname!r}") from exc

    hostname = parsed.hostname.lower().rstrip(".")
    if not hostname:
        raise ValueError("URL must include a hostname.")
    if hostname in _BLOCKED_HOSTS or hostname.endswith(".localhost"):
        raise ValueError(f"Blocked host: {hostname}")
    if hostname.endswith(".local") or hostname.endswith(".internal"):
        raise ValueError(f"Blocked internal host: {hostname}")

    # If the hostname is itself an IP literal, reject it pre-DNS so platform
    # quirks (decimal-encoded IPv4, IPv4-mapped IPv6, etc.) can't slip through
    # or trigger unnecessary DNS calls.
    try:
        literal = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None and _is_blocked_address(literal):
        raise ValueError(f"Blocked private/reserved IP: {literal}")

    return hostname


def _validate_url(url: str) -> str:
    """Validate URL: require http(s), valid syntax, and no blocked host/IP literal."""
    _check_syntax(urlparse(url))
    return url


async def _enforce_request_syntax(request: httpx.Request) -> None:
    """httpx request hook: enforce ``_check_syntax`` on the initial URL and every redirect."""
    _check_syntax(urlparse(str(request.url)))


async def _stream_response(
    client: httpx.AsyncClient, url: str
) -> tuple[bytes, httpx.Response, str]:
    """Stream ``GET url`` (following redirects), enforcing the size cap and egress errors.

    Returns ``(body_bytes, final_response, final_url)``. Streams the body so an
    over-cap response is rejected mid-flight rather than after a full download.
    """
    import httpx

    from memtomem.egress_transport import egress_refusal

    try:
        async with client.stream("GET", url, follow_redirects=True) as resp:
            resp.raise_for_status()
            cl_header = resp.headers.get("content-length", "")
            try:
                cl = int(cl_header) if cl_header else 0
            except ValueError:
                cl = 0
            if cl > _MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"Response Content-Length {cl} exceeds size cap ({_MAX_RESPONSE_BYTES} bytes)"
                )
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > _MAX_RESPONSE_BYTES:
                    raise ValueError(
                        f"Response body exceeds size cap ({_MAX_RESPONSE_BYTES} bytes)"
                    )
                chunks.append(chunk)
            return b"".join(chunks), resp, str(resp.url)
    except httpx.TooManyRedirects as exc:
        raise ValueError(f"Too many redirects (>{_MAX_REDIRECTS})") from exc
    except httpx.ConnectError as exc:
        refused = egress_refusal(exc)
        if refused is not None:
            raise ValueError(str(refused)) from exc
        raise


async def fetch_url(
    url: str,
    output_dir: Path,
    *,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    force_unsafe: bool = False,
    scope: str = "user",
    index_guard: WriteTargetGuard | None = None,
) -> Path:
    """Fetch a URL into a markdown file and return its path (see :func:`fetch_url_with_text`)."""
    file_path, _ = await fetch_url_with_text(
        url,
        output_dir,
        client=client,
        resolver=resolver,
        force_unsafe=force_unsafe,
        scope=scope,
        index_guard=index_guard,
    )
    return file_path


async def fetch_url_with_text(
    url: str,
    output_dir: Path,
    *,
    client: httpx.AsyncClient | None = None,
    resolver: Resolver | None = None,
    force_unsafe: bool = False,
    scope: str = "user",
    index_guard: WriteTargetGuard | None = None,
) -> tuple[Path, str]:
    """Fetch a URL, convert HTML to markdown, and save to a file.

    Returns the path and the exact text written, which is the text the redaction
    guard scanned: an indexer told to honour ``force_unsafe`` binds the valve to
    those bytes (``IndexEngine.index_file(valve_text=…)``).

    SSRF protection: ``_check_syntax`` rejects non-HTTP(S) schemes, blocked
    hostnames (``localhost``, ``.local``, ``.internal``), and private/reserved
    IP literals before connecting and on every redirect hop. When ``client`` is
    not supplied, delivery goes through
    :class:`~memtomem.egress_transport.EgressTransport` so
    :class:`~memtomem.egress_transport.EgressBackend` resolves asynchronously,
    refuses the whole DNS answer if any address is blocked, keeps the hostname
    URL intact for ``Host`` / TLS SNI / cert verification, ignores ambient
    environment proxies, and races allowed addresses with Happy Eyeballs
    fallback (#2769).

    Args:
        url: The URL to fetch.
        output_dir: Directory to save the markdown file.
        client: Optional pre-built `httpx.AsyncClient`, intended for tests
            that inject a `MockTransport`. The caller is responsible for
            closing it; production code should leave this `None`.
        resolver: Optional async DNS resolver override for tests using the
            managed :class:`~memtomem.egress_transport.EgressTransport`.
        index_guard: Target guard checked before persisting the fetched file.

    Returns:
        Path to the saved markdown file and the text written.

    Raises:
        ValueError: If the URL or any redirect targets a blocked host or
            resolved private/internal address, exceeds the redirect limit, or
            exceeds the response size cap.
        httpx.HTTPError: On network, DNS resolution, or non-2xx HTTP failures.
    """
    import httpx

    _check_syntax(urlparse(url))

    if client is None:
        from memtomem.egress_transport import EgressTransport

        async with httpx.AsyncClient(
            transport=EgressTransport(resolver=resolver),
            follow_redirects=True,
            max_redirects=_MAX_REDIRECTS,
            timeout=_REQUEST_TIMEOUT,
            event_hooks={"request": [_enforce_request_syntax]},
        ) as managed:
            body_bytes, final_resp, saved_url = await _stream_response(managed, url)
    else:
        body_bytes, final_resp, saved_url = await _stream_response(client, url)

    encoding = final_resp.encoding or "utf-8"
    body = body_bytes.decode(encoding, errors="replace")
    content_type = final_resp.headers.get("content-type", "")

    if "text/html" in content_type or body.strip().startswith("<"):
        markdown = _html_to_markdown(body)
    elif "text/markdown" in content_type or "text/plain" in content_type:
        markdown = body
    else:
        markdown = f"```\n{body}\n```"

    slug = _url_to_slug(saved_url)
    file_path = output_dir / f"{slug}.md"

    header = f"---\nsource: {saved_url}\n---\n\n"
    final = header + markdown
    guard = enforce_write_guard(
        final,
        surface="mcp_fetch",
        force_unsafe=force_unsafe,
        scope=scope,
        audit_context={"host": urlparse(saved_url).hostname or ""},
    )
    if guard.decision.startswith("blocked"):
        raise FetchPrivacyError(
            "Fetched content was blocked by the redaction guard before persistence"
        )
    if index_guard is not None:
        refusal = refuse_replace_target(file_path, index_guard)
        if refusal is not None:
            raise FetchTargetRefusedError(file_path, refusal)
    atomic_write_text(file_path, final, mode=0o600)

    return file_path, final


def _url_to_slug(url: str) -> str:
    """Convert a URL to a filesystem-safe slug."""
    # Remove protocol
    slug = re.sub(r"^https?://", "", url)
    # Replace non-alphanumeric with hyphens
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", slug)
    # Trim and limit length
    slug = slug.strip("-")[:80]
    return slug or "fetched"


def _html_to_markdown(html: str) -> str:
    """Simple HTML to markdown conversion without external dependencies."""
    import html as html_mod

    text = html

    # Remove script/style blocks
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<style[^>]*>.*?</style>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<nav[^>]*>.*?</nav>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<footer[^>]*>.*?</footer>", "", text, flags=re.DOTALL | re.IGNORECASE)

    # Headers — loop from h6 down so inner tags render before their
    # enclosing outer tag consumes them.
    for i in range(6, 0, -1):

        def _replace_header(m: re.Match[str], lvl: int = i) -> str:
            return f"\n{'#' * lvl} {m.group(1).strip()}\n"

        text = re.sub(
            rf"<h{i}[^>]*>(.*?)</h{i}>",
            _replace_header,
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )

    # Bold/italic
    text = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<(em|i)>(.*?)</\1>", r"*\2*", text, flags=re.DOTALL | re.IGNORECASE)

    # Links
    text = re.sub(
        r'<a[^>]+href="([^"]*)"[^>]*>(.*?)</a>',
        r"[\2](\1)",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )

    # Code blocks
    text = re.sub(
        r"<pre[^>]*><code[^>]*>(.*?)</code></pre>",
        r"\n```\n\1\n```\n",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    text = re.sub(
        r"<pre[^>]*>(.*?)</pre>", r"\n```\n\1\n```\n", text, flags=re.DOTALL | re.IGNORECASE
    )
    text = re.sub(r"<code>(.*?)</code>", r"`\1`", text, flags=re.DOTALL | re.IGNORECASE)

    # Lists
    text = re.sub(r"<li[^>]*>(.*?)</li>", r"\n- \1", text, flags=re.DOTALL | re.IGNORECASE)

    # Paragraphs and breaks
    text = re.sub(r"<p[^>]*>(.*?)</p>", r"\n\1\n", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<hr\s*/?>", "\n---\n", text, flags=re.IGNORECASE)

    # Remove remaining tags
    text = re.sub(r"<[^>]+>", "", text)

    # Decode HTML entities
    text = html_mod.unescape(text)

    # Clean up whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    lines = [line.strip() for line in text.split("\n")]
    text = "\n".join(lines)

    return text.strip()
