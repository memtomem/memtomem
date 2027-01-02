"""A configured URL reaches logs and error text as its origin only.

The provider clients run for real here, over a transport that answers in memory.
"""

from __future__ import annotations

import logging
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from click.testing import CliRunner

from helpers import StubCtx, set_home
from memtomem import _http_urls
from memtomem.cli import _bootstrap, cli
from memtomem.config import EmbeddingConfig, LLMConfig
from memtomem.embedding import retry
from memtomem.embedding.factory import create_embedder
from memtomem.errors import EmbeddingError, LLMError
from memtomem.inference_endpoints import origin_of
from memtomem.llm.factory import create_llm

ORIGIN = "http://127.0.0.1:9"
URL = "http://usermark:passmark@127.0.0.1:9/pathmark?api_key=querymark"
MARKS = ("usermark", "passmark", "pathmark", "querymark")

PROVIDERS = {
    "embedding-ollama": lambda: create_embedder(
        EmbeddingConfig(provider="ollama", model="m", dimension=3, base_url=URL)
    ),
    "embedding-openai": lambda: create_embedder(
        EmbeddingConfig(provider="openai", model="m", dimension=3, base_url=URL, api_key="k")
    ),
    "llm-ollama": lambda: create_llm(
        LLMConfig(enabled=True, provider="ollama", model="m", base_url=URL)
    ),
    "llm-openai": lambda: create_llm(
        LLMConfig(enabled=True, provider="openai", model="m", base_url=URL, api_key="k")
    ),
    "llm-anthropic": lambda: create_llm(
        LLMConfig(enabled=True, provider="anthropic", model="m", base_url=URL, api_key="k")
    ),
}


def shown(text: str) -> list[str]:
    return [mark for mark in MARKS if mark in text]


@pytest.fixture(autouse=True)
def _no_wait_between_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=AsyncMock()))


@pytest.fixture
def request_log(caplog: pytest.LogCaptureFixture):
    """httpx's own log lines, with the filter as a memtomem process installs it."""
    logger = logging.getLogger("httpx")
    before = list(logger.filters)
    _http_urls.log_request_origins_only()
    caplog.set_level(logging.DEBUG)
    yield lambda: [r.getMessage() for r in caplog.records if r.name == "httpx"]
    logger.filters[:] = before


async def _ask(provider: object) -> None:
    if hasattr(provider, "generate"):
        await provider.generate("a prompt")
    else:
        await provider.embed_texts(["a text"])


@pytest.mark.parametrize("status", [400, 401, 404, 500, "refused"])
@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_failing_provider_is_named_by_its_origin(
    monkeypatch: pytest.MonkeyPatch, request_log, caplog, name: str, status: int | str
) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        assert "querymark" in str(request.url), "the credential must still be sent"
        asked.append(request.method)
        if status == "refused":
            raise httpx.ConnectError("All connection attempts failed", request=request)
        return httpx.Response(int(status), json={})

    _answer_with(monkeypatch, answer)
    provider = PROVIDERS[name]()
    with pytest.raises((EmbeddingError, LLMError)) as failed:
        await _ask(provider)
    await provider.close()

    formatted = "".join(traceback.format_exception(failed.value))
    assert asked, "the request never reached the transport"
    assert not shown(formatted), formatted
    assert not shown(caplog.text), caplog.text
    if status == "refused" and name != "embedding-openai":
        assert f" at {ORIGIN}. " in str(failed.value)
    if status in (400, 401):
        assert f"HTTP {status}" in str(failed.value) or "API key" in str(failed.value)
    if status != "refused":
        assert request_log() and all(ORIGIN in line for line in request_log())


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_reason_the_server_worded_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, request_log, caplog, name: str
) -> None:
    """A server may put the path it was asked for into its reason phrase."""

    def answer(request: httpx.Request) -> httpx.Response:
        reason = f"Bad path {request.url.path}".encode()
        assert b"pathmark" in reason
        return httpx.Response(400, extensions={"reason_phrase": reason})

    _answer_with(monkeypatch, answer)
    provider = PROVIDERS[name]()
    with pytest.raises(Exception) as failed:
        await _ask(provider)
    await provider.close()

    formatted = "".join(traceback.format_exception(failed.value))
    assert not shown(formatted + caplog.text), formatted + caplog.text
    assert f"HTTP 400 Bad Request from {ORIGIN}" in str(failed.value)
    assert set(request_log()) == {f'HTTP Request: POST {ORIGIN} "HTTP/1.1 400 Bad Request"'}


def _answer_with(monkeypatch: pytest.MonkeyPatch, answer) -> None:
    real = httpx.AsyncClient

    def client(**kwargs: object) -> httpx.AsyncClient:
        kwargs.pop("transport", None)
        return real(**kwargs, transport=httpx.MockTransport(answer))

    monkeypatch.setattr(httpx, "AsyncClient", client)


async def test_a_working_provider_is_logged_by_its_origin(
    monkeypatch: pytest.MonkeyPatch, request_log
) -> None:
    _answer_with(monkeypatch, lambda _r: httpx.Response(200, json={"embeddings": [[1.0, 0, 0]]}))
    provider = PROVIDERS["embedding-ollama"]()
    await _ask(provider)
    await provider.close()
    assert request_log() == [f'HTTP Request: POST {ORIGIN} "HTTP/1.1 200 OK"']


def test_the_filter_is_installed_once_and_only_by_a_memtomem_process() -> None:
    """Importing memtomem changes nothing for a program that uses it as a library."""
    import subprocess
    import sys

    code = (
        "import logging, memtomem, memtomem.integrations.langgraph\n"
        "print(len(logging.getLogger('httpx').filters))\n"
        "from memtomem.server.lifespan import _setup_logging\n"
        "_setup_logging(); _setup_logging()\n"
        "print(len(logging.getLogger('httpx').filters))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["0", "1"], out.stderr


def _write_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    import json

    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", tmp_path / ".memtomem" / "config.json")
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "a.md").write_text("# Deploy\n\nblue green\n", encoding="utf-8")
    (tmp_path / ".memtomem").mkdir()
    (tmp_path / ".memtomem" / "config.json").write_text(
        json.dumps(
            {
                "embedding": {
                    "provider": "ollama",
                    "model": "m",
                    "dimension": 3,
                    "base_url": URL,
                },
                "indexing": {"memory_dirs": [str(notes)], "auto_discover": False},
            }
        ),
        encoding="utf-8",
    )
    return notes


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_password_that_breaks_the_url_is_not_quoted(name: str, caplog) -> None:
    provider = PROVIDERS[name]()
    provider._config.base_url = "http://user:passmark/more@host.example/v1"
    with pytest.raises(Exception) as failed:
        await _ask(provider)
    formatted = "".join(traceback.format_exception(failed.value))
    assert "not a valid URL" in formatted
    assert not shown(formatted + caplog.text)


@pytest.mark.parametrize(
    "url",
    [
        "usermark:passmark@host.example/v1",
        "ftp://usermark:passmark@host.example/v1",
        "https:///pathmark/v1",
        "https:////pathmark.example/v1",
        "https:////pathmark.example?key=querymark",
        "https://usermark:1234/pathmark@host.example/v1",
        "https://usermark:1234?querymark@host.example/v1",
        "https://usermark:1234#pathmark@host.example/v1",
        "https://usermark:1234/pathmark@host.example/../v1",
        "https://host.example\\pathmark/v1",
        "https://host.example pathmark/v1",
        "https://host.example,pathmark/v1",
        "https://[fe80::1%25eth0,pathmark]/v1",
        "http://[fe80::1%이더넷_usermark]/pathmark/v1",
        "https://usermark:passmark@h.example/\ud800/pathmark/v1?key=querymark",
        f"https://h.example/{'한' * 7400}/pathmark/v1",
        f"https://h.example/{'한' * 7400}/pathmark?key=querymark",
        f"https://h.example/v1?k={' ' * 22000}&key=querymark",
        f"https://{'한' * 7400}_usermark@h.example/v1",
        f"https://h.example/v1#{'한' * 7400}_pathmark",
    ],
    ids=[
        "no-scheme",
        "another-scheme",
        "no-host",
        "path-read-as-host",
        "path-before-query",
        "slash-in-password",
        "question-mark-in-password",
        "hash-in-password",
        "dot-segments",
        "backslash",
        "space",
        "comma",
        "ipv6-zone",
        "non-ascii-ipv6-zone",
        "lone-surrogate",
        "over-long-path-v1",
        "over-long-path-query",
        "over-long-query-spaces",
        "over-long-user",
        "over-long-fragment",
    ],
)
@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_url_that_is_no_http_origin_is_refused_unquoted(
    monkeypatch: pytest.MonkeyPatch, name: str, url: str, caplog
) -> None:
    """httpx reads ``user:password@host`` as scheme ``user``, and names it when asked to send."""
    built: list[object] = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: built.append(kwargs))
    provider = PROVIDERS[name]()
    provider._config.base_url = url
    with pytest.raises((EmbeddingError, LLMError)) as failed:
        await _ask(provider)
    formatted = "".join(traceback.format_exception(failed.value))
    assert "base_url" in formatted
    assert "not a valid URL" in formatted
    assert not shown(formatted + caplog.text)
    assert "Remote inference:" not in caplog.text
    assert built == []


@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_a_url_whose_parse_overflows_names_base_url_unquoted(
    monkeypatch: pytest.MonkeyPatch, name: str, caplog
) -> None:
    def overflow(_url: str) -> httpx.URL:
        raise OverflowError("Python int too large to convert to C ssize_t")

    monkeypatch.setattr(httpx, "URL", overflow)
    provider = PROVIDERS[name]()
    provider._config.base_url = URL
    with pytest.raises((EmbeddingError, LLMError)) as failed:
        await _ask(provider)
    formatted = "".join(traceback.format_exception(failed.value))
    assert "base_url" in formatted
    assert "not a valid URL" in formatted
    assert not shown(formatted + caplog.text)


@pytest.mark.parametrize(
    "url",
    [
        "http://[fe80::1%이더넷]/v1",
        f"https://h.example/{'한' * 7400}/v1",
    ],
    ids=["non-ascii-ipv6-zone", "over-long-path-v1"],
)
def test_mm_index_names_base_url_when_httpx_cannot_read_or_rebuild_it(
    tmp_path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    import json

    notes = _write_config(tmp_path, monkeypatch)
    path = tmp_path / ".memtomem" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["embedding"] |= {"provider": "openai", "api_key": "k", "base_url": url}
    path.write_text(json.dumps(config), encoding="utf-8")
    result = CliRunner().invoke(cli, ["index", str(notes)])
    assert result.exit_code == 1, result.output
    assert "base_url" in result.output
    assert "not a valid URL" in result.output
    assert "proxy" not in result.output


@pytest.mark.parametrize(
    ("url", "start"),
    [
        # The way out for an endpoint whose path has ``@``, which is refused as it stands.
        ("https://gw.example/u/%40me", "https://gw.example/u/%40me/"),
        ("https://gw.example/u/%40me/v1", "https://gw.example/u/%40me/"),
        ("https://a@corp.example:pw@gw.example", "https://a%40corp.example:pw@gw.example/"),
        ("https://DOMAIN\\user:pw@gw.example", "https://DOMAIN%5Cuser:pw@gw.example/"),
        ("https://[fe80::1%25eth0]:8080", "https://[fe80::1%25eth0]:8080/"),
    ],
    ids=["encoded-at", "encoded-at-v1", "at-in-user", "backslash-in-user", "ipv6-zone"],
)
@pytest.mark.parametrize("name", list(PROVIDERS))
async def test_an_unusual_url_that_is_written_plainly_is_requested(
    monkeypatch: pytest.MonkeyPatch, name: str, url: str, start: str
) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(400)

    _answer_with(monkeypatch, answer)
    provider = PROVIDERS[name]()
    provider._config.base_url = url
    with pytest.raises((EmbeddingError, LLMError), match="HTTP 400"):
        await _ask(provider)
    await provider.close()
    assert len(asked) == 1 and asked[0].startswith(start), asked


def test_mm_status_does_not_show_a_password_that_ends_the_host_early(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    _write_config(tmp_path, monkeypatch)
    path = tmp_path / ".memtomem" / "config.json"
    written = path.read_text(encoding="utf-8")
    miswritten = written.replace(URL, "https://usermark:1234/passmark@host.example/v1")
    assert miswritten != written
    path.write_text(miswritten, encoding="utf-8")
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 0, result.output
    assert "  - embedding (ollama) -> an unreadable URL: sends note text" in result.output
    assert not shown(result.output + caplog.text)


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://[fe80::1%이더넷]/v1", id="zone"),
        pytest.param("https://h.example/" + "한" * 7400 + "/v1", id="over-long"),
        pytest.param("https://h.example/\ud800/v1", id="surrogate"),
    ],
)
def test_mm_status_reports_a_base_url_that_cannot_be_read(
    tmp_path, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    import json

    _write_config(tmp_path, monkeypatch)
    path = tmp_path / ".memtomem" / "config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["embedding"] |= {"provider": "openai", "base_url": url}
    path.write_text(json.dumps(config), encoding="utf-8")
    result = CliRunner().invoke(cli, ["status"])
    assert result.exit_code == 0, result.output
    assert "  - embedding (openai) -> an unreadable URL: sends note text" in result.output


def test_other_httpx_records_are_left_as_they_are(request_log) -> None:
    logger = logging.getLogger("httpx")
    logger.info("Attempt %d: %s", 2, "retrying")
    logger.info("status %s for %s", httpx.codes.OK, httpx.Headers({"a": "b"}))
    assert request_log() == ["Attempt 2: retrying", "status 200 for Headers({'a': 'b'})"]


def test_a_status_that_is_an_enum_still_formats(request_log) -> None:
    """``httpx.codes`` is an httpx type too; only the URL is one to replace."""
    logging.getLogger("httpx").info(
        'HTTP Request: %s %s "%s %d %s"',
        "POST",
        httpx.URL(URL),
        "HTTP/1.1",
        httpx.codes.BAD_REQUEST,
        "Bad path /pathmark",
    )
    assert request_log() == [f'HTTP Request: POST {ORIGIN} "HTTP/1.1 400 Bad Request"']


@pytest.mark.parametrize(
    ("name", "config", "dialled"),
    [
        (
            "embedding",
            lambda: create_embedder(EmbeddingConfig(provider="ollama", model="m", dimension=3)),
            "http://localhost:11434",
        ),
        (
            "llm",
            lambda: create_llm(
                LLMConfig(enabled=True, provider="anthropic", model="m", api_key="k")
            ),
            "https://api.anthropic.com",
        ),
    ],
    ids=["ollama-embedding", "anthropic"],
)
async def test_a_default_base_url_is_named_by_the_origin_that_is_dialled(
    monkeypatch: pytest.MonkeyPatch, name: str, config, dialled: str
) -> None:
    """The setting is empty, or Ollama's address, for these; the client dials another."""

    asked: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        asked.append(origin_of(str(request.url)))
        raise httpx.ConnectError("All connection attempts failed", request=request)

    _answer_with(monkeypatch, refuse)
    provider = config()
    with pytest.raises((EmbeddingError, LLMError)) as failed:
        await _ask(provider)
    await provider.close()
    assert set(asked) == {dialled}
    assert f" at {dialled}. " in str(failed.value)


def test_the_base_url_a_client_is_given_is_checked_too() -> None:
    """For a caller that has no setting to pass as ``configured``."""
    with pytest.raises(httpx.UnsupportedProtocol, match="not a valid URL"):
        _http_urls.open_client(base_url="ftp://host.example")


def test_a_tab_inside_a_header_value_can_be_sent() -> None:
    headers = {"x-api-key": "abc\tdef"}
    assert _http_urls.check_headers(headers) is headers
    with pytest.raises(httpx.LocalProtocolError):
        _http_urls.check_headers({"x-api-key": "abc\t"})


_BAD_PROXIES = {
    "no-url": "http://proxymark:bad",
    "another-scheme": "ftp://usermark@proxymark.example/pathmark?key=querymark",
}


@pytest.fixture
def bad_proxy(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy from the environment that httpx cannot use, and nothing that switches it off."""
    for name in ("NO_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("HTTPS_PROXY", _BAD_PROXIES[request.param])
    monkeypatch.setenv("ALL_PROXY", _BAD_PROXIES[request.param])


@pytest.mark.parametrize("bad_proxy", list(_BAD_PROXIES), indirect=True)
def test_a_proxy_that_cannot_be_used_is_not_quoted(bad_proxy: None) -> None:
    """httpx answers ``ValueError`` for a scheme it does not know, with the proxy URL in it."""
    with pytest.raises(httpx.UnsupportedProtocol) as failed:
        _http_urls.open_client(base_url="https://host.example")
    assert "base_url" not in str(failed.value)
    assert "proxymark" not in str(failed.value) and not shown(str(failed.value))


@pytest.mark.parametrize("bad_proxy", list(_BAD_PROXIES), indirect=True)
async def test_cohere_does_not_quote_a_proxy_that_cannot_be_used(bad_proxy: None) -> None:
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.cohere import CohereReranker

    reranker = CohereReranker(RerankConfig(enabled=True, provider="cohere", api_key="k"))
    results = [SimpleNamespace(chunk=SimpleNamespace(content="x"))]
    with pytest.raises(httpx.UnsupportedProtocol) as failed:
        await reranker.rerank("q", results, 1)
    formatted = "".join(traceback.format_exception(failed.value))
    assert "proxymark" not in formatted and not shown(formatted)


def test_a_webhook_url_without_a_scheme_is_not_quoted() -> None:
    from memtomem.server.webhooks import _validate_webhook_url

    reason = _validate_webhook_url("usermark:passmark@host.example/pathmark")
    assert reason == "unsupported scheme (must be http or https)"


async def test_the_web_ui_installs_the_filter_when_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In its lifespan, which a uvicorn worker runs too; ``main()`` it does not run."""
    from fastapi import FastAPI

    from memtomem.web import app as web_app

    class _Stop(Exception):
        pass

    logger = logging.getLogger("httpx")
    before = list(logger.filters)
    logger.filters[:] = []
    at_the_first_step: list[str] = []

    async def first_step() -> None:
        at_the_first_step.extend(type(f).__name__ for f in logger.filters)
        raise _Stop

    monkeypatch.setattr(web_app, "_acquire_lifecycle_barrier_settled", first_step)
    try:
        with pytest.raises(_Stop):
            async with web_app._lifespan(FastAPI()):
                pass
    finally:
        logger.filters[:] = before
    assert at_the_first_step == ["_OriginOnly"]


@pytest.mark.parametrize("key", ["keymark\n", "keymark ", "keymark\u2019"])
@pytest.mark.parametrize("name", ["embedding-openai", "llm-openai", "llm-anthropic"])
async def test_a_key_that_cannot_be_sent_is_not_quoted(name: str, key: str, caplog) -> None:
    """httpx answers ``Illegal header value b'Bearer <key>'``."""
    provider = PROVIDERS[name]()
    provider._config.base_url = ORIGIN
    provider._config.api_key = key
    with pytest.raises(Exception) as failed:
        await _ask(provider)
    formatted = "".join(traceback.format_exception(failed.value))
    assert "the configured API key has a line break" in formatted
    assert "keymark" not in formatted + caplog.text


async def test_cohere_does_not_quote_a_key_that_cannot_be_sent(caplog) -> None:
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.cohere import CohereReranker

    reranker = CohereReranker(RerankConfig(enabled=True, provider="cohere", api_key="keymark\n"))
    reranker._client = SimpleNamespace(post=AsyncMock(), aclose=AsyncMock())
    results = [SimpleNamespace(chunk=SimpleNamespace(content="x"))]
    assert await reranker.rerank("q", results, 1) == results
    reranker._client.post.assert_not_awaited()
    assert "Cohere rerank failed" in caplog.text
    assert "the configured API key has a line break" in caplog.text
    assert "keymark" not in caplog.text


def _refuse_every_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("All connection attempts failed", request=request)

    _answer_with(monkeypatch, refuse)


def test_mm_index_names_the_origin(tmp_path, monkeypatch: pytest.MonkeyPatch, caplog) -> None:
    notes = _write_config(tmp_path, monkeypatch)
    _refuse_every_connection(monkeypatch)
    caplog.set_level(logging.DEBUG)
    result = CliRunner().invoke(cli, ["index", str(notes)])
    assert f"Cannot connect to Ollama at {ORIGIN}." in result.output
    assert not shown(result.output + caplog.text)


def test_mm_logs_the_origin_of_a_request(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The command installs the filter itself; the ``request_log`` fixture is not used."""
    notes = _write_config(tmp_path, monkeypatch)
    _answer_with(monkeypatch, lambda _r: httpx.Response(200, json={"embeddings": [[1.0, 0, 0]]}))
    logger = logging.getLogger("httpx")
    before = list(logger.filters)
    logger.filters.clear()
    caplog.set_level(logging.DEBUG)
    try:
        result = CliRunner().invoke(cli, ["index", str(notes)])
    finally:
        logger.filters[:] = before
    assert result.exit_code == 0, result.output
    assert f'HTTP Request: POST {ORIGIN} "HTTP/1.1 200 OK"' in caplog.text
    assert not shown(result.output + caplog.text)


async def test_mem_index_replies_with_the_origin(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem.runtime.components import close_components, create_components
    from memtomem.server.context import AppContext
    from memtomem.server.tools.indexing import mem_index

    notes = _write_config(tmp_path, monkeypatch)
    _refuse_every_connection(monkeypatch)
    components = await create_components()
    try:
        reply = await mem_index(
            path=str(notes), ctx=StubCtx(AppContext.from_components(components))
        )
    finally:
        await close_components(components)
    assert f"Cannot connect to Ollama at {ORIGIN}." in reply
    assert not shown(reply)


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        (URL, ORIGIN),
        ("https://hooks.example.com/services/T0/B0/token", "https://hooks.example.com"),
        ("https://[::1]:8443/v1", "https://[::1]:8443"),
        ("https://api.example.com", "https://api.example.com"),
        ("not a url passmark", "an unreadable URL"),
        ("http://user:passmark/more@host.example", "an unreadable URL"),
        ("", "an unreadable URL"),
        ("https://usermark:1234/ss@host.example/v1", "an unreadable URL"),
        ("https://host.example\\passmark", "an unreadable URL"),
        ("//usermark:1234/ss@host.example", "an unreadable URL"),
    ],
)
def test_origin_of(url: str, origin: str) -> None:
    assert origin_of(url) == origin
