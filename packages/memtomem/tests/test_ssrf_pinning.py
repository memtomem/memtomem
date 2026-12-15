"""Egress-policy regression tests for the URL fetcher (#2769).

``fetch_url`` delivers through :class:`~memtomem.egress_transport.EgressTransport`
and :class:`~memtomem.egress_transport.EgressBackend`, enforcing the shared
egress policy where the socket opens:

- ``_check_syntax`` / ``_validate_url`` reject invalid schemes, blocked
  hostnames (``localhost``, ``.local``, ``.internal``), and private/reserved
  IP literals pre-DNS, both on the initial URL and on every redirect hop.
- ``EgressBackend.connect_tcp`` resolves asynchronously, refuses the entire DNS
  answer if any returned IP is private/reserved (mixed public+private answers,
  decimal-encoded IPv4, IPv4-mapped IPv6), and races allowed addresses with
  Happy Eyeballs fallback.
- Requests keep their original hostname URL so ``Host`` headers, IDNA encoding,
  TLS SNI, and redirect handling stay stock, and ambient ``HTTP(S)_PROXY``
  variables are ignored.
- Response body is rejected when ``Content-Length`` or accumulated stream bytes
  exceed the configured cap.
"""

from __future__ import annotations

import socket
import threading
from urllib.parse import urlparse

import anyio
import httpcore
import httpx
import pytest

from memtomem import egress_transport
from memtomem.indexing.url_fetcher import (
    _check_syntax,
    _validate_url,
    fetch_url,
    fetch_url_with_text,
)


def _ai(ip: str, port: int = 443, family: int | None = None) -> tuple:
    """Build a ``getaddrinfo``-shaped tuple for the given IP."""
    if family is None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port) if family == socket.AF_INET else (ip, port, 0, 0)
    return (family, socket.SOCK_STREAM, 0, "", sockaddr)


def _resolver_for(mapping: dict[str, tuple[str, ...]]):
    """Build an async ``EgressBackend`` resolver from ``host -> (ip, ...)``."""
    calls: list[str] = []

    async def resolver(host: str, port: int, *, type: int = 0, **_kw):
        calls.append(host)
        if host in mapping:
            return [_ai(ip, port) for ip in mapping[host]]
        raise socket.gaierror(socket.EAI_NONAME, f"no fake mapping for {host!r}")

    return resolver, calls


class _FakeHttpStream(httpcore.AsyncNetworkStream):
    """Minimal ``httpcore.AsyncNetworkStream`` speaking HTTP/1.1 in memory."""

    def __init__(self, handler, connect_addr: str) -> None:
        self._handler = handler
        self._connect_addr = connect_addr
        self._buffer = bytearray()
        self._response = bytearray()
        self.tls_hostname: str | None = None
        self.wire_requests: list[bytes] = []
        self.closed = False

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self._response:
            return b""
        chunk = bytes(self._response[:max_bytes])
        del self._response[:max_bytes]
        return chunk

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._buffer.extend(buffer)
        if b"\r\n\r\n" in self._buffer:
            raw = bytes(self._buffer)
            self._buffer.clear()
            self.wire_requests.append(raw)
            self._response.extend(self._handler(raw, self))

    async def aclose(self) -> None:
        self.closed = True

    async def start_tls(
        self,
        ssl_context,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.tls_hostname = server_hostname
        return self

    def get_extra_info(self, info: str):
        return None


def _http_response(
    status: int,
    reason: str = "OK",
    *,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
) -> bytes:
    hdrs = dict(headers or {})
    if body and "content-length" not in {k.lower() for k in hdrs}:
        hdrs["Content-Length"] = str(len(body))
    hdrs.setdefault("Connection", "close")
    head = [f"HTTP/1.1 {status} {reason}"]
    for k, v in hdrs.items():
        head.append(f"{k}: {v}")
    return ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body


@pytest.fixture
def fake_network(monkeypatch):
    """Patch ``AnyIOBackend.connect_tcp`` to serve HTTP/1.1 bytes per IP."""

    def install(handler, *, fail_ips: set[str] | None = None):
        connect_calls: list[tuple[str, int]] = []
        streams: list[_FakeHttpStream] = []
        failing = fail_ips or set()

        async def connect_tcp(_backend, host: str, port: int, **_kwargs):
            connect_calls.append((host, port))
            if host in failing:
                raise httpcore.ConnectError(f"refused by {host}")
            stream = _FakeHttpStream(handler, host)
            streams.append(stream)
            return stream

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect_tcp)
        return connect_calls, streams

    return install


# ----------------------------------------------------------------------------
# _check_syntax / _validate_url fast path
# ----------------------------------------------------------------------------


class TestSyntaxFastPath:
    def test_blocks_ipv4_mapped_ipv6_literal(self):
        with pytest.raises(ValueError, match="Blocked"):
            _validate_url("http://[::ffff:127.0.0.1]/")

    def test_blocks_local_internal_and_localhost_variants(self):
        for bad in (
            "http://localhost/test",
            "http://localhost./test",
            "http://sub.localhost/test",
            "http://myserver.local/api",
            "http://myserver.local./api",
            "http://db.internal/query",
        ):
            with pytest.raises(ValueError, match="Blocked"):
                _validate_url(bad)

    def test_blocks_new_ranges_as_literals(self):
        for bad in ("http://100.64.0.1/", "http://[fec0::1]/"):
            with pytest.raises(ValueError, match="Blocked private"):
                _validate_url(bad)

    def test_blocks_invalid_port(self):
        with pytest.raises(ValueError, match="invalid port"):
            _check_syntax(urlparse("http://example.com:bad/"))

    def test_allows_public_ip_literals_and_hostnames(self):
        for ok in (
            "https://example.com/",
            "https://8.8.8.8/",
            "https://[2001:4860:4860::8888]/",
            "https://[::ffff:8.8.8.8]/",
        ):
            assert _validate_url(ok) == ok


# ----------------------------------------------------------------------------
# fetch_url — end-to-end through EgressTransport + EgressBackend
# ----------------------------------------------------------------------------


class TestFetchUrlEgress:
    async def test_keeps_hostname_for_host_sni_and_idn(self, fake_network, tmp_path):
        resolver, dns_calls = _resolver_for({"xn--bcher-kva.example": ("93.184.216.34",)})

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            return _http_response(200, body=b"hello", headers={"Content-Type": "text/plain"})

        connect_calls, streams = fake_network(handler)
        out = await fetch_url("https://bücher.example/page", tmp_path, resolver=resolver)

        assert dns_calls == ["xn--bcher-kva.example"]
        assert connect_calls == [("93.184.216.34", 443)]
        assert len(streams) == 1
        assert streams[0].tls_hostname == "xn--bcher-kva.example"
        wire = streams[0].wire_requests[0].decode("ascii")
        assert "GET /page HTTP/1.1\r\n" in wire
        assert "Host: xn--bcher-kva.example\r\n" in wire
        assert "hello" in out.read_text(encoding="utf-8")

    async def test_ip_literal_https_passes_ip_to_start_tls(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"8.8.8.8": ("8.8.8.8",)})

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            return _http_response(200, body=b"ok", headers={"Content-Type": "text/plain"})

        connect_calls, streams = fake_network(handler)
        await fetch_url("https://8.8.8.8/", tmp_path, resolver=resolver)

        assert connect_calls == [("8.8.8.8", 443)]
        assert streams[0].tls_hostname == "8.8.8.8"

    async def test_mixed_dns_answer_refused_before_connect(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"mixed.example": ("93.184.216.34", "10.0.0.1")})
        connect_calls, _ = fake_network(lambda raw, s: _http_response(200, body=b"no"))

        with pytest.raises(ValueError, match="Blocked private/reserved IP"):
            await fetch_url("https://mixed.example/", tmp_path, resolver=resolver)
        assert connect_calls == []

    async def test_ipv4_mapped_ipv6_dns_answer_refused_before_connect(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"mapped.example": ("::ffff:127.0.0.1",)})
        connect_calls, _ = fake_network(lambda raw, s: _http_response(200, body=b"no"))

        with pytest.raises(ValueError, match="Blocked private/reserved IP"):
            await fetch_url("https://mapped.example/", tmp_path, resolver=resolver)
        assert connect_calls == []

    @pytest.mark.parametrize("host", ["2130706433", "127.1"])
    async def test_obfuscated_ipv4_resolved_to_loopback_refused(self, fake_network, tmp_path, host):
        resolver, dns_calls = _resolver_for({host: ("127.0.0.1",)})
        connect_calls, _ = fake_network(lambda raw, s: _http_response(200, body=b"no"))

        with pytest.raises(ValueError, match="Blocked private/reserved IP"):
            await fetch_url(f"http://{host}/", tmp_path, resolver=resolver)
        assert dns_calls == [host]
        assert connect_calls == []

    async def test_falls_back_when_first_public_ip_fails(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"multi.example": ("93.184.216.34", "93.184.216.35")})
        connect_calls, _ = fake_network(
            lambda raw, s: _http_response(
                200, body=b"fallback", headers={"Content-Type": "text/plain"}
            ),
            fail_ips={"93.184.216.34"},
        )

        out = await fetch_url("https://multi.example/", tmp_path, resolver=resolver)
        assert connect_calls == [("93.184.216.34", 443), ("93.184.216.35", 443)]
        assert "fallback" in out.read_text(encoding="utf-8")

    async def test_dns_rebinding_between_hops_caught_at_connect(self, fake_network, tmp_path):
        call_count = [0]

        async def rebinding_resolver(host: str, port: int, *, type: int = 0, **_kw):
            call_count[0] += 1
            if call_count[0] == 1:
                return [_ai("93.184.216.34", port)]
            return [_ai("10.0.0.1", port)]

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            return _http_response(
                302, "Found", headers={"Location": "https://rebound.example/secret"}
            )

        connect_calls, _ = fake_network(handler)
        with pytest.raises(ValueError, match="Blocked private/reserved IP"):
            await fetch_url("https://public.example/", tmp_path, resolver=rebinding_resolver)
        assert connect_calls == [("93.184.216.34", 443)]

    async def test_redirect_to_private_host_blocked(self, fake_network, tmp_path):
        resolver, _ = _resolver_for(
            {
                "public.example.com": ("93.184.216.34",),
                "internal.example.com": ("10.0.0.5",),
            }
        )

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            if stream._connect_addr == "93.184.216.34":
                return _http_response(
                    302, "Found", headers={"Location": "https://internal.example.com/secret"}
                )
            return _http_response(200, body=b"leaked")

        connect_calls, _ = fake_network(handler)
        with pytest.raises(ValueError, match="Blocked private/reserved IP"):
            await fetch_url("https://public.example.com/", tmp_path, resolver=resolver)
        assert connect_calls == [("93.184.216.34", 443)]

    @pytest.mark.parametrize(
        "target",
        [
            "http://myserver.local/secret",
            "http://db.internal/secret",
            "http://localhost/secret",
            "file:///etc/passwd",
        ],
    )
    async def test_redirect_to_blocked_syntax_refused_before_dns(
        self, fake_network, tmp_path, target
    ):
        resolver, dns_calls = _resolver_for({"public.example.com": ("93.184.216.34",)})

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            return _http_response(302, "Found", headers={"Location": target})

        connect_calls, _ = fake_network(handler)
        with pytest.raises(ValueError):
            await fetch_url("https://public.example.com/", tmp_path, resolver=resolver)
        assert dns_calls == ["public.example.com"]
        assert connect_calls == [("93.184.216.34", 443)]

    async def test_redirect_to_public_followed_and_saved_under_final_url(
        self, fake_network, tmp_path
    ):
        resolver, _ = _resolver_for(
            {
                "a.example.com": ("93.184.216.34",),
                "b.example.com": ("8.8.8.8",),
            }
        )

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            if stream._connect_addr == "93.184.216.34":
                return _http_response(
                    302, "Found", headers={"Location": "https://b.example.com/landed"}
                )
            return _http_response(200, body=b"final", headers={"Content-Type": "text/plain"})

        connect_calls, _ = fake_network(handler)
        out, text = await fetch_url_with_text("https://a.example.com/", tmp_path, resolver=resolver)
        assert connect_calls == [("93.184.216.34", 443), ("8.8.8.8", 443)]
        assert "source: https://b.example.com/landed" in text
        assert "final" in out.read_text(encoding="utf-8")

    async def test_ignores_ambient_proxy_env(self, fake_network, tmp_path, monkeypatch):
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        resolver, _ = _resolver_for({"example.com": ("93.184.216.34",)})
        connect_calls, _ = fake_network(
            lambda raw, s: _http_response(
                200, body=b"direct", headers={"Content-Type": "text/plain"}
            )
        )

        out = await fetch_url("https://example.com/", tmp_path, resolver=resolver)
        assert connect_calls == [("93.184.216.34", 443)]
        assert "direct" in out.read_text(encoding="utf-8")

    async def test_resolves_asynchronously_off_event_loop_thread(
        self, fake_network, tmp_path, monkeypatch
    ):
        event_loop_tid = threading.get_ident()
        resolver_tids: list[int] = []
        real_anyio_getaddrinfo = anyio.getaddrinfo

        def fake_socket_getaddrinfo(host, port, *args, **kwargs):
            resolver_tids.append(threading.get_ident())
            return [_ai("93.184.216.34", port)]

        monkeypatch.setattr(socket, "getaddrinfo", fake_socket_getaddrinfo)
        monkeypatch.setattr(egress_transport.anyio, "getaddrinfo", real_anyio_getaddrinfo)
        fake_network(
            lambda raw, s: _http_response(
                200, body=b"async", headers={"Content-Type": "text/plain"}
            )
        )

        out = await fetch_url("https://example.com/", tmp_path)
        assert resolver_tids, "default resolver should have resolved the host"
        assert all(tid != event_loop_tid for tid in resolver_tids)
        assert "async" in out.read_text(encoding="utf-8")

    async def test_resolver_failure_raises_connect_error(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({})
        connect_calls, _ = fake_network(lambda raw, s: _http_response(200, body=b"no"))

        with pytest.raises(httpx.ConnectError, match="could not resolve"):
            await fetch_url("https://nonexistent.invalid/", tmp_path, resolver=resolver)
        assert connect_calls == []

    async def test_too_many_redirects_aborts(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"example.com": ("93.184.216.34",)})

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            return _http_response(302, "Found", headers={"Location": "https://example.com/next"})

        fake_network(handler)
        with pytest.raises(ValueError, match="Too many redirects"):
            await fetch_url("https://example.com/", tmp_path, resolver=resolver)

    async def test_304_not_modified_raises_not_silently_empty(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"example.com": ("93.184.216.34",)})
        fake_network(lambda raw, s: _http_response(304, "Not Modified"))

        with pytest.raises(httpx.HTTPStatusError):
            await fetch_url("https://example.com/", tmp_path, resolver=resolver)

    async def test_302_without_location_raises(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"example.com": ("93.184.216.34",)})
        fake_network(lambda raw, s: _http_response(302, "Found"))

        with pytest.raises(httpx.HTTPStatusError):
            await fetch_url("https://example.com/", tmp_path, resolver=resolver)

    async def test_response_size_cap_via_content_length(self, fake_network, tmp_path):
        resolver, _ = _resolver_for({"example.com": ("93.184.216.34",)})
        fake_network(
            lambda raw, s: _http_response(
                200,
                body=b"x",
                headers={
                    "Content-Type": "text/plain",
                    "Content-Length": str(60 * 1024 * 1024),
                },
            )
        )

        with pytest.raises(ValueError, match="exceeds size cap"):
            await fetch_url("https://example.com/", tmp_path, resolver=resolver)

    async def test_response_size_cap_via_streamed_body(self, tmp_path):
        oversize = b"a" * (60 * 1024 * 1024)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=oversize, headers={"content-type": "text/plain"})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(ValueError, match="exceeds size cap"):
                await fetch_url("https://example.com/", tmp_path, client=client)
        finally:
            await client.aclose()


# ----------------------------------------------------------------------------
# Mutation validation: prove the transport gate is non-vacuous
# ----------------------------------------------------------------------------


class TestEgressMutationValidation:
    async def test_stock_transport_without_egress_backend_would_connect_to_private_ip(
        self, fake_network, tmp_path, monkeypatch
    ):
        """With ``EgressTransport`` replaced by stock ``httpx.AsyncHTTPTransport``,
        a redirect to a host resolving to ``10.0.0.5`` is NOT refused — proving
        the tests above rely on ``EgressTransport`` rather than passing vacuously.
        """
        monkeypatch.setattr(
            egress_transport, "EgressTransport", lambda **_kw: httpx.AsyncHTTPTransport()
        )
        monkeypatch.setattr(
            anyio,
            "getaddrinfo",
            _resolver_for(
                {"public.example": ("93.184.216.34",), "internal.example": ("10.0.0.5",)}
            )[0],
        )

        def handler(raw: bytes, stream: _FakeHttpStream) -> bytes:
            if b"Host: public.example" in raw:
                return _http_response(
                    302, "Found", headers={"Location": "https://internal.example/secret"}
                )
            return _http_response(200, body=b"leaked", headers={"Content-Type": "text/plain"})

        connect_calls, _ = fake_network(handler)
        out = await fetch_url("https://public.example/", tmp_path)
        assert ("internal.example", 443) in connect_calls
        assert "leaked" in out.read_text(encoding="utf-8")


# Sanity check the test file's own helper — keeps later refactors honest.
def test_ai_helper_shape():
    info = _ai("1.2.3.4", 443)
    assert info[0] == socket.AF_INET
    assert info[4] == ("1.2.3.4", 443)
    info6 = _ai("2001:db8::1", 443)
    assert info6[0] == socket.AF_INET6
    assert info6[4] == ("2001:db8::1", 443, 0, 0)
