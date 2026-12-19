"""Public CLI/MCP entry points, provider wire contracts and credential lifecycle."""

import asyncio
import errno
import json
import logging
import os
import stat
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import httpx
import httpx2
import portalocker
import pytest
from click.testing import CliRunner

from memtomem._runtime_paths import ensure_runtime_dir, runtime_dir, validate_runtime_dir
from memtomem.cli import cli
from memtomem.collections import credentials, notion, notion_auth, service
from memtomem.collections.common import CollectionError
from memtomem.context import _atomic
from memtomem.server.tools import collections
from memtomem.server.tools.meta import mem_do

QUERY = "private deployment decision 9181"
EXCERPT = "private excerpt 19c4"
LINK = "https://example.slack.com/archives/C123/p543"


@pytest.fixture
def vault(monkeypatch, tmp_path):
    store = {}

    class NativeStore:
        def get_password(self, service, name):
            return store.get(name)

        def delete_password(self, service, name):
            del store[name]

        def set_password(self, service, name, data):
            store[name] = data

    monkeypatch.setattr(credentials, "_backend", NativeStore)
    monkeypatch.setattr(credentials, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(credentials, "ensure_runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(collections, "_get_server_transport", lambda: "stdio")
    return store


def mock_http(monkeypatch, handler):
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs),
    )


def run_cli(*args):
    return CliRunner().invoke(cli, ["collection", *args])


def mcp_search(name):
    return json.loads(
        asyncio.run(mem_do("collection_search", {"collection": name, "query": QUERY}))
    )


def test_search_parity_and_no_retention(monkeypatch, vault, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    calls = []
    visible = True

    def handler(req):
        assert str(req.url) == "https://slack.com/api/assistant.search.context"
        assert req.headers["authorization"] == "Bearer xoxp-test"
        assert req.headers["content-type"] == "application/json; charset=utf-8"
        calls.append(json.loads(req.content))
        rows = (
            [
                {
                    "channel_name": "release",
                    "channel_id": "C123",
                    "content": EXCERPT,
                    "permalink": LINK,
                }
            ]
            if visible
            else []
        )
        return httpx.Response(200, json={"ok": True, "results": {"messages": rows}})

    mock_http(monkeypatch, handler)
    credentials.replace("slack", {"access_token": "xoxp-test"})
    before = dict(vault)
    result = run_cli("search", "slack", QUERY, "--json")
    assert result.exit_code == 0, result.output
    hit = {"collection": "slack", "title": "release", "url": LINK, "excerpt": EXCERPT}
    assert (
        json.loads(result.stdout)
        == mcp_search("slack")
        == {"collection": "slack", "results": [hit]}
    )
    visible = False
    assert mcp_search("slack")["results"] == []
    assert (
        calls
        == [
            {
                "query": QUERY,
                "content_types": ["messages"],
                "channel_types": ["public_channel"],
                "limit": 10,
            }
        ]
        * 3
    )
    assert vault == before
    assert all(p.stat().st_size == 0 for p in tmp_path.iterdir())
    assert all(text not in caplog.text for text in (QUERY, EXCERPT, "xoxp-test"))


@pytest.mark.parametrize(
    ("status", "slack_code", "expected"),
    [
        (401, "", "reauth_required"),
        (403, "", "permission_denied"),
        (200, "token_revoked", "reauth_required"),
        (200, "missing_scope", "permission_denied"),
        (429, "", "rate_limited"),
        (503, "", "provider_error"),
    ],
)
def test_provider_errors_are_not_empty_results(monkeypatch, vault, status, slack_code, expected):
    mock_http(
        monkeypatch,
        lambda _: httpx.Response(
            status, headers={"Retry-After": "9"}, json={"ok": False, "error": slack_code}
        ),
    )
    credentials.replace("slack", {"access_token": "xoxp-test"})
    result = run_cli("search", "slack", QUERY, "--json")
    assert result.exit_code == 1
    error = json.loads(result.stdout)
    assert error == mcp_search("slack")
    assert error["code"] == expected and "results" not in error
    if status == 429:
        assert error["retry_after"] == "9"


def test_timeout_and_missing_connection(monkeypatch, vault):
    def timeout(request):
        raise httpx.ReadTimeout(QUERY)

    mock_http(monkeypatch, timeout)
    assert mcp_search("slack")["code"] == "not_connected"
    credentials.replace("slack", {"access_token": "xoxp-test"})
    response = mcp_search("slack")
    assert response["code"] == "timeout"
    assert QUERY not in str(response)
    assert mcp_search("notion")["code"] == "not_connected"


@pytest.mark.parametrize("transport", ["streamable-http", "sse", None])
async def test_remote_mcp_rejected_before_keychain(monkeypatch, transport):
    monkeypatch.setattr(collections, "_get_server_transport", lambda: transport)
    monkeypatch.setattr(credentials, "load", lambda _: pytest.fail("read keychain"))
    for action, params in [
        ("collection_list", {}),
        ("collection_search", {"collection": "slack", "query": QUERY}),
    ]:
        assert json.loads(await mem_do(action, params))["code"] == "local_only"


def test_connection_status_disconnect_and_failed_replacement(monkeypatch, vault):
    def handle(req):
        assert req.url.path == "/api/auth.test"
        good = req.headers["authorization"] == "Bearer xoxp-valid"
        return httpx.Response(
            200,
            json={"ok": good, "error": "invalid_auth"},
            headers={"x-oauth-scopes": "search:read.public"},
        )

    mock_http(monkeypatch, handle)
    asyncio.run(service.connect("slack", "xoxp-valid"))
    with pytest.raises(CollectionError, match="Reconnect"):
        asyncio.run(service.connect("slack", "xoxp-refused"))
    assert credentials.load("slack") == {"access_token": "xoxp-valid"}
    assert json.loads(run_cli("list", "--json").output) == json.loads(
        asyncio.run(mem_do("collection_list"))
    )
    assert run_cli("disconnect", "slack").exit_code == 0
    assert run_cli("disconnect", "slack").exit_code == 0
    assert not vault


ALL_PAGES = {"created_date_range": {"start_date": "1970-01-01"}}
WIRE_ARGS = {"query": QUERY, "query_type": "internal", "filters": ALL_PAGES}


def notion_wire(
    monkeypatch,
    *,
    legacy=False,
    result_type="workspace_search",
    status=200,
    paged=False,
    notification_status=202,
    tool_error=None,
):
    searches = []
    result = {
        "type": result_type,
        "results": [{"title": "Deploy", "url": "https://notion.so/test", "highlight": EXCERPT}],
    }

    def handler(req):
        assert req.url.host == "mcp.notion.com"
        assert req.headers["authorization"] == "Bearer testtoken"
        msg = json.loads(req.content)
        method = msg["method"]
        if method == "initialize":
            body = {
                "protocolVersion": "2025-11-25",
                "serverInfo": {"name": "notion", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif method.startswith("notifications/"):
            return httpx2.Response(notification_status)
        elif method == "tools/list":
            search_tool = {"name": "notion-search", "inputSchema": {"type": "object"}}
            forbidden = {"name": "notion-ai-search", "inputSchema": {"type": "object"}}
            if paged and not (msg.get("params") or {}).get("cursor"):
                # A forbidden tool listed only on a later page still blocks the query.
                body = {"tools": [search_tool], "nextCursor": "page-2"}
            elif paged:
                body = {"tools": [forbidden]}
            else:
                body = {"tools": [search_tool] + ([forbidden] if legacy else [])}
        else:
            assert method == "tools/call"
            searches.append(msg["params"])
            if status != 200:
                return httpx2.Response(status, headers={"Retry-After": "8"})
            if tool_error is not None:
                error = {"error": tool_error}
                body = {"isError": True, "content": [{"type": "text", "text": json.dumps(error)}]}
            else:
                body = {"content": [{"type": "text", "text": json.dumps(result)}]}
        return httpx2.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": body})

    client = httpx2.AsyncClient
    monkeypatch.setattr(
        httpx2,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx2.MockTransport(handler), **kwargs),
    )
    return searches


def test_notion_real_mcp_transport_and_result_parity(monkeypatch, vault, caplog):
    caplog.set_level(logging.DEBUG)
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    cli_result = run_cli("search", "notion", QUERY, "--json")
    assert cli_result.exit_code == 0, cli_result.output
    assert json.loads(cli_result.stdout) == mcp_search("notion")
    assert json.loads(cli_result.stdout)["results"][0]["excerpt"] == EXCERPT
    assert all(text not in caplog.text for text in (QUERY, EXCERPT, "testtoken"))
    assert [(p["name"], p["arguments"]) for p in calls] == [("notion-search", WIRE_ARGS)] * 2


@pytest.mark.parametrize(
    ("legacy", "kind", "status", "code"),
    [
        (True, "workspace_search", 200, "unsupported_scope"),
        (False, "ai_search", 200, "unsupported_scope"),
        (False, "", 429, "rate_limited"),
        (False, "", 401, "reauth_required"),
    ],
)
def test_notion_search_scope_and_status(monkeypatch, vault, legacy, kind, status, code):
    calls = notion_wire(monkeypatch, legacy=legacy, result_type=kind, status=status)
    credentials.replace("notion", {"access_token": "testtoken"})
    res = mcp_search("notion")
    assert res["code"] == code
    assert len(calls) == (0 if legacy else 1)
    if status == 429:
        assert res["retry_after"] == "8"


def test_ai_search_tool_on_a_later_page_blocks_the_query(monkeypatch, vault):
    calls = notion_wire(monkeypatch, paged=True)
    credentials.replace("notion", {"access_token": "testtoken"})
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert calls == []


async def test_notion_oauth_loopback_and_pkce(monkeypatch, vault):
    import base64
    import hashlib

    recorded = {}

    def handle(req):
        if req.url.path == "/register":
            recorded["redirect"] = json.loads(req.content)["redirect_uris"][0]
            return httpx.Response(201, json={"client_id": "native"})
        assert req.url.path == "/token"
        data = parse_qs(req.content.decode())
        digest = hashlib.sha256(data["code_verifier"][0].encode()).digest()
        assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == recorded["challenge"]
        assert data["redirect_uri"] == [recorded["redirect"]]
        assert data["code"] == ["valid"]
        return httpx.Response(
            200,
            json={
                "access_token": "testtoken",
                "refresh_token": "refresh",
                "token_type": "bearer",
                "expires_in": 3600,
            },
        )

    def browser(url):
        args = parse_qs(urlsplit(url).query)
        assert args["code_challenge_method"] == ["S256"]
        recorded["challenge"] = args["code_challenge"][0]
        with pytest.raises(HTTPError) as refused:
            urlopen(recorded["redirect"] + "?code=invalid&state=other", timeout=2)
        assert refused.value.code == 400
        state = args["state"][0]
        # Blank values are present values: an empty issuer or a blank second code is refused.
        for query in (
            f"code=valid&state={state}&iss=",
            f"code=valid&code=&state={state}",
            f"code=&state={state}",
            f"error=&state={state}",
            f"error=a&error=b&state={state}",
        ):
            with pytest.raises(HTTPError) as refused:
                urlopen(recorded["redirect"] + "?" + query, timeout=2)
            assert refused.value.code == 400
        with urlopen(
            recorded["redirect"] + "?code=valid&state=" + args["state"][0], timeout=2
        ) as response:
            return response.status == 200

    mock_http(monkeypatch, handle)
    monkeypatch.setattr(notion_auth.webbrowser, "open", browser)
    probes = notion_wire(monkeypatch)
    await service.connect("notion")
    assert credentials.load("notion")["refresh_token"] == "refresh"
    probe = {"query": "memtomem connection check", "query_type": "internal", "filters": ALL_PAGES}
    assert [(p["name"], p["arguments"]) for p in probes] == [("notion-search", probe)]


def test_refresh_reads_latest_credentials_and_honors_disconnect(monkeypatch, vault):
    old = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "native"}
    credentials.replace("notion", old)
    requests = []

    def token(req):
        requests.append(req)
        return httpx.Response(
            200,
            json={
                "access_token": "new",
                "token_type": "bearer",
                "refresh_token": "two",
                "expires_in": 3600,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(token), **kwargs)
    )
    assert notion_auth.usable_record(old)["access_token"] == "new"
    assert notion_auth.usable_record(old)["access_token"] == "new"
    assert len(requests) == 1 and credentials.load("notion")["refresh_token"] == "two"
    credentials.disconnect("notion")
    with pytest.raises(CollectionError, match="Connect Notion"):
        notion_auth.usable_record(old)


def test_notion_mcp_rate_limit_in_successful_http_response():
    reply = SimpleNamespace(
        is_error=True,
        structured_content={"error": {"code": "rate_limited", "retry_after_seconds": 17}},
    )
    with pytest.raises(CollectionError) as refused:
        notion._hits(reply)
    assert refused.value.code == "rate_limited" and refused.value.retry_after == "17"


def test_missing_native_keyring_is_reported_without_network(monkeypatch):
    def locked(*args):
        raise CollectionError("keyring_unavailable", "Credential store unavailable.")

    monkeypatch.setattr(credentials, "load", locked)
    monkeypatch.setattr(collections, "_get_server_transport", lambda: "stdio")
    result = json.loads(run_cli("list", "--json").stdout)
    assert {row["status"] for row in result["collections"]} == {"keyring_unavailable"}
    assert mcp_search("slack")["code"] == "keyring_unavailable"
    assert run_cli("search", "other", QUERY, "--json").exit_code == 1


@pytest.mark.parametrize("token", ["xoxp-a\nb", "xoxp-a\rb", "xoxp-a b", "xoxp-é"])
def test_header_unsafe_tokens_never_reach_http(monkeypatch, vault, token):
    # An HTTP client echoes a rejected header value into its exception and DEBUG log.
    mock_http(monkeypatch, lambda req: pytest.fail("sent a request"))
    with pytest.raises(CollectionError) as refused:
        asyncio.run(service.connect("slack", token))
    assert refused.value.code == "invalid_token" and not vault
    vault["slack"] = json.dumps({"access_token": token})
    assert mcp_search("slack")["code"] == "reauth_required"


def test_deeply_nested_provider_json_is_an_invalid_response(monkeypatch, vault):
    nested = "[" * 100_000 + "]" * 100_000
    mock_http(monkeypatch, lambda _: httpx.Response(200, content=nested))
    credentials.replace("slack", {"access_token": "xoxp-test"})
    result = run_cli("search", "slack", QUERY, "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout)["code"] == "invalid_response"


@pytest.mark.parametrize(
    ("reply", "code", "refresh"),
    [
        ({"expires_in": 10**400}, "invalid_response", None),
        ({"access_token": "new\ntoken"}, "invalid_response", None),
        ({"refresh_token": 7}, "invalid_response", None),
        ({"refresh_token": ""}, "invalid_response", None),
        ({"refresh_token": None}, None, "one"),
        ({}, None, "one"),
    ],
)
def test_refresh_reply_validation(monkeypatch, vault, reply, code, refresh):
    old = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "native"}
    credentials.replace("notion", old)
    body = {"access_token": "testtoken", "token_type": "bearer", "expires_in": 3600, **reply}
    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)), **kwargs
        ),
    )
    calls = notion_wire(monkeypatch)
    result = mcp_search("notion")
    if code:
        assert result["code"] == code
        assert credentials.load("notion") == old and calls == []
    else:
        assert "results" in result, result
        assert credentials.load("notion")["refresh_token"] == refresh


def test_notion_deeply_nested_text_block_is_an_invalid_response():
    nested = "[" * 100_000 + "]" * 100_000
    reply = SimpleNamespace(
        is_error=False,
        structured_content=None,
        content=[SimpleNamespace(type="text", text=nested)],
    )
    with pytest.raises(CollectionError) as refused:
        notion._hits(reply)
    assert refused.value.code == "invalid_response"


def test_mixed_source_reply_blocks_later_searches_until_reconnect(monkeypatch, vault):
    calls = notion_wire(monkeypatch, result_type="ai_search")
    credentials.replace("notion", {"access_token": "testtoken"})
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert len(calls) == 1
    # Later searches are refused before anything is sent, through both surfaces.
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert json.loads(run_cli("search", "notion", QUERY, "--json").stdout)["code"] == (
        "unsupported_scope"
    )
    assert len(calls) == 1
    statuses = {
        r["collection"]: r["status"]
        for r in json.loads(run_cli("list", "--json").stdout)["collections"]
    }
    assert statuses["notion"] == "unsupported_scope"
    credentials.replace("notion", {"access_token": "testtoken"})
    assert "blocked" not in credentials.load("notion")


def test_pre_send_refusal_does_not_block(monkeypatch, vault):
    calls = notion_wire(monkeypatch, legacy=True)
    credentials.replace("notion", {"access_token": "testtoken"})
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert calls == [] and "blocked" not in credentials.load("notion")


async def test_mixed_source_probe_keeps_the_working_connection(monkeypatch, vault):
    working = {"access_token": "working", "refresh_token": "r", "client_id": "c"}
    credentials.replace("notion", working)

    async def authorize():
        return {"access_token": "testtoken", "refresh_token": "n", "client_id": "c"}

    monkeypatch.setattr(notion_auth, "authorize", authorize)
    notion_wire(monkeypatch, result_type="ai_search")
    with pytest.raises(CollectionError) as refused:
        await service.connect("notion")
    assert refused.value.code == "unsupported_scope"
    assert credentials.load("notion") == working


def test_refresh_does_not_unblock_a_connection_blocked_meanwhile(monkeypatch, vault):
    stale = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "c"}
    credentials.replace("notion", {**stale, "blocked": True})
    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client(
            transport=httpx.MockTransport(lambda _: pytest.fail("refreshed")), **kwargs
        ),
    )
    with pytest.raises(CollectionError) as refused:
        notion_auth.usable_record(stale)
    assert refused.value.code == "unsupported_scope"
    assert credentials.load("notion")["blocked"] is True


def test_unusable_runtime_dir_is_a_collection_error(monkeypatch, vault, tmp_path):
    def unusable():
        raise PermissionError("runtime dir")

    monkeypatch.setattr(credentials, "ensure_runtime_dir", unusable)
    result = run_cli("disconnect", "slack")
    assert result.exit_code == 1 and "runtime directory" in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


def test_late_block_leaves_a_newer_connection_alone(vault):
    searched = {"access_token": "old", "client_id": "first"}
    credentials.replace("notion", {"access_token": "new", "client_id": "second"})
    credentials.block("notion", searched)
    assert "blocked" not in credentials.load("notion")
    # Refresh rotates the access token but keeps the client: still the same connection.
    credentials.replace("notion", {"access_token": "rotated", "client_id": "first"})
    credentials.block("notion", searched)
    assert credentials.load("notion")["blocked"] is True


def test_scope_leak_outranks_a_tolerated_http_error(monkeypatch, vault):
    # The SDK carries on after a failed notification; the later mixed-source reply wins.
    calls = notion_wire(monkeypatch, result_type="ai_search", notification_status=400)
    credentials.replace("notion", {"access_token": "testtoken"})
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert len(calls) == 1 and credentials.load("notion")["blocked"] is True


def test_block_lands_on_the_connection_that_searched(monkeypatch, vault):
    # A is expired when the search reads it; a reconnect to B lands before the refresh,
    # so B's token is the one sent, and B is the connection to block.
    first = {"access_token": "old", "expires_at": 1, "refresh_token": "r", "client_id": "a"}
    second = {"access_token": "testtoken", "refresh_token": "s", "client_id": "b"}
    credentials.replace("notion", first)
    load = credentials.load
    reads = []

    def reconnect_after_the_locked_read(name):
        # The search reads once to refuse early and again under the search lock; the
        # second read is the one it acts on, so the reconnect lands right after it.
        record = load(name)
        reads.append(record)
        if len(reads) == 2:
            monkeypatch.setattr(credentials, "load", load)
            credentials.replace("notion", second)
        return record

    usable = notion_auth.usable_record
    refreshed = []

    def recording_usable_record(record):
        result = usable(record)
        refreshed.append((record, result))
        return result

    monkeypatch.setattr(credentials, "load", reconnect_after_the_locked_read)
    monkeypatch.setattr(notion_auth, "usable_record", recording_usable_record)
    calls = notion_wire(monkeypatch, result_type="ai_search")
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert reads == [first, first]
    assert refreshed == [(first, second)]
    assert len(calls) == 1
    assert credentials.load("notion") == {**second, "blocked": True}
    assert credentials._unconfirmed_path("notion", second).exists()
    assert not credentials._unconfirmed_path("notion", first).exists()


def _search_through(surface):
    if surface == "mcp":
        return mcp_search("notion")
    return json.loads(run_cli("search", "notion", QUERY, "--json").stdout)


@pytest.mark.parametrize("surface", ["mcp", "cli"])
def test_failed_block_still_reports_the_scope(monkeypatch, vault, surface):
    def locked(*args):
        raise CollectionError("busy", "Another collection credential update is in progress.")

    calls = notion_wire(monkeypatch, result_type="ai_search")
    credentials.replace("notion", {"access_token": "testtoken"})
    monkeypatch.setattr(credentials, "block", locked)
    result = _search_through(surface)
    assert result["code"] == "unsupported_scope"
    assert "could not be saved" in result["error"] and "may still show" in result["error"]
    assert "mm collection connect notion" in result["error"]
    # The unconfirmed record refuses the next search, without asserting what happened.
    result = _search_through(surface)
    assert result["code"] == "unsupported_scope"
    assert result["error"].startswith("memtomem cannot confirm")
    assert len(calls) == 1


def _refuse_saving_a_block(monkeypatch):
    save = credentials.save

    def refuse(collection, record):
        if record.get("blocked"):
            raise CollectionError(
                "keyring_unavailable", "The OS credential store is unavailable or locked."
            )
        save(collection, record)

    monkeypatch.setattr(credentials, "save", refuse)


def test_a_block_the_credential_store_refused_still_stops_the_next_search(monkeypatch, vault):
    calls = notion_wire(monkeypatch, result_type="ai_search")
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    _refuse_saving_a_block(monkeypatch)
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert "blocked" not in credentials.load("notion")
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert len(calls) == 1


def _first_waits_for_a_second(entered, second_entered):
    """Let the first caller wait briefly for a second one, so overlapping callers overlap."""

    async def wait():
        if len(entered) == 1:
            try:
                await asyncio.wait_for(second_entered.wait(), 0.5)
            except TimeoutError:
                pass
        else:
            second_entered.set()

    return wait


async def test_concurrent_searches_send_nothing_after_an_observed_leak(monkeypatch, vault):
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    entered: list[str] = []
    wait = _first_waits_for_a_second(entered, asyncio.Event())

    async def leak(token, query, on_scope_leak=None):
        entered.append(query)
        await wait()
        if on_scope_leak is not None:
            on_scope_leak()
        raise notion.ScopeLeak()

    monkeypatch.setattr(notion, "search", leak)
    results = await asyncio.gather(
        service.search("notion", "first"),
        service.search("notion", "second"),
        return_exceptions=True,
    )
    # Either caller may reach the lock first; only one may send.
    assert len(entered) == 1
    assert [getattr(r, "code", r) for r in results] == ["unsupported_scope"] * 2


async def test_concurrent_searches_run_one_at_a_time(monkeypatch, vault):
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    entered: list[str] = []
    running, most = 0, 0
    wait = _first_waits_for_a_second(entered, asyncio.Event())

    async def found(token, query, on_scope_leak=None):
        nonlocal running, most
        entered.append(query)
        running += 1
        most = max(most, running)
        await wait()
        running -= 1
        return []

    monkeypatch.setattr(notion, "search", found)
    results = await asyncio.gather(
        service.search("notion", "first"), service.search("notion", "second")
    )
    assert sorted(entered) == ["first", "second"] and most == 1
    assert results == [{"collection": "notion", "results": []}] * 2


def _unconfirmed(tmp_path):
    return sorted(tmp_path.glob("collection-notion-*.unconfirmed"))


def test_a_search_that_cannot_be_recorded_is_not_sent(monkeypatch, vault, tmp_path):
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    real_open = credentials.os.open

    def refuse_record(path, *args):
        if str(path).endswith(".unconfirmed"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_open(path, *args)

    monkeypatch.setattr(credentials.os, "open", refuse_record)
    result = mcp_search("notion")
    assert result["code"] == "runtime_unavailable" and "not sent" in result["error"]
    assert calls == [] and _unconfirmed(tmp_path) == []


def test_a_record_that_cannot_be_closed_is_removed_and_not_sent(monkeypatch, vault, tmp_path):
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    real_open, real_close = credentials.os.open, credentials.os.close
    records: set[int] = set()

    def opening(path, *args):
        fd = real_open(path, *args)
        if str(path).endswith(".unconfirmed"):
            records.add(fd)
        return fd

    def closing(fd):
        real_close(fd)
        if fd in records:
            # Forget it first: the number can be handed out again once it is closed.
            records.discard(fd)
            raise OSError(errno.EIO, "close")

    monkeypatch.setattr(credentials.os, "open", opening)
    monkeypatch.setattr(credentials.os, "close", closing)
    result = mcp_search("notion")
    assert result["code"] == "runtime_unavailable" and "not sent" in result["error"]
    assert calls == [] and _unconfirmed(tmp_path) == []
    monkeypatch.setattr(credentials.os, "open", real_open)
    monkeypatch.setattr(credentials.os, "close", real_close)
    assert mcp_search("notion")["results"] and len(calls) == 1


def test_an_unusable_runtime_dir_sends_no_search(monkeypatch, vault):
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})

    def unusable():
        raise PermissionError("runtime dir")

    monkeypatch.setattr(credentials, "ensure_runtime_dir", unusable)
    assert mcp_search("notion")["code"] == "runtime_unavailable"
    assert calls == []


def test_a_confirmed_search_clears_its_record(monkeypatch, vault, tmp_path):
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    assert mcp_search("notion")["results"]
    assert _unconfirmed(tmp_path) == []
    assert mcp_search("notion")["results"]
    assert len(calls) == 2


@pytest.mark.parametrize("leftover", ["file", "directory"])
@pytest.mark.parametrize("surface", ["mcp", "cli"])
def test_a_leftover_record_refuses_until_reconnect(monkeypatch, vault, tmp_path, leftover, surface):
    # What a search leaves when its process dies before its result is recorded.
    calls = notion_wire(monkeypatch)
    record = {"access_token": "testtoken", "client_id": "first"}
    credentials.replace("notion", record)
    path = credentials._unconfirmed_path("notion", record)
    if leftover == "directory":
        path.mkdir()
    else:
        path.write_bytes(b"\x00garbage")
    result = _search_through(surface)
    assert result["code"] == "unsupported_scope"
    assert result["error"].startswith("memtomem cannot confirm")
    assert calls == []
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "second"})
    assert _search_through(surface)["results"]
    assert len(calls) == 1


def test_a_leftover_directory_refuses_like_windows_reports_it(monkeypatch, vault, tmp_path):
    # Windows answers an exclusive create over a directory with an access error, not
    # FileExistsError; the leftover must still read as unconfirmed, not as a broken dir.
    calls = notion_wire(monkeypatch)
    record = {"access_token": "testtoken", "client_id": "first"}
    credentials.replace("notion", record)
    credentials._unconfirmed_path("notion", record).mkdir()
    real_open = credentials.os.open

    def windows_open(path, flags, *args):
        if str(path).endswith(".unconfirmed") and credentials.os.path.isdir(path):
            raise PermissionError(errno.EACCES, "Access is denied")
        return real_open(path, flags, *args)

    monkeypatch.setattr(credentials.os, "open", windows_open)
    result = mcp_search("notion")
    assert result["code"] == "unsupported_scope"
    assert result["error"].startswith("memtomem cannot confirm")
    assert calls == []


def _no_refresh(monkeypatch):
    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client(
            transport=httpx.MockTransport(lambda _: pytest.fail("refreshed")), **kwargs
        ),
    )


def test_an_unconfirmed_expired_connection_is_not_refreshed(monkeypatch, vault):
    calls = notion_wire(monkeypatch)
    expired = {"access_token": "testtoken", "expires_at": 1, "refresh_token": "r", "client_id": "c"}
    credentials.replace("notion", expired)
    credentials._unconfirmed_path("notion", expired).touch()
    _no_refresh(monkeypatch)
    assert mcp_search("notion")["code"] == "unsupported_scope"
    assert calls == [] and credentials.load("notion") == expired


def test_refresh_checks_the_connection_it_would_refresh(monkeypatch, vault):
    # A was read; B, expired and unconfirmed, is stored by the time the refresh runs.
    first = {"access_token": "a", "expires_at": 1, "refresh_token": "r", "client_id": "a"}
    second = {"access_token": "b", "expires_at": 1, "refresh_token": "s", "client_id": "b"}
    credentials.replace("notion", second)
    credentials._unconfirmed_path("notion", second).touch()
    cleared = []
    monkeypatch.setattr(credentials, "clear_legacy", cleared.append)
    _no_refresh(monkeypatch)
    with pytest.raises(CollectionError) as refused:
        notion_auth.usable_record(first)
    assert refused.value.code == "unsupported_scope"
    assert cleared == [] and credentials.load("notion") == second


async def _drain(*tasks):
    """Cancel what a failed test left running and wait for it, so no lock outlives it."""
    pending = [task for task in tasks if task is not None and not task.done()]
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def test_a_cancelled_search_blocks_nothing(monkeypatch, vault, tmp_path):
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    sending, release, contending = asyncio.Event(), asyncio.Event(), asyncio.Event()
    taken = []
    lock = credentials.async_file_lock

    def counted(path, *, timeout, **kwargs):
        # Called right before the caller awaits the lock: the second call is the waiter.
        taken.append(path)
        if len(taken) == 2:
            contending.set()
        return lock(path, timeout=timeout, **kwargs)

    async def hang(token, query, on_scope_leak=None):
        sending.set()
        await release.wait()
        return []

    monkeypatch.setattr(credentials, "async_file_lock", counted)
    monkeypatch.setattr(notion, "search", hang)
    holder = asyncio.create_task(service.search("notion", "held"))
    waiter = None
    try:
        await asyncio.wait_for(sending.wait(), _WAIT_S)
        # One caller cancelled while it waits for the lock, the other while its query is out.
        waiter = asyncio.create_task(service.search("notion", "waiting"))
        await asyncio.wait_for(contending.wait(), _WAIT_S)
        for task in (waiter, holder):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    finally:
        await _drain(waiter, holder)
    assert _unconfirmed(tmp_path) == []
    release.set()
    assert await service.search("notion", "after") == {"collection": "notion", "results": []}


async def test_a_cancellation_after_a_leak_keeps_the_record(monkeypatch, vault, tmp_path):
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    entered = []
    observed = asyncio.Event()

    async def leak_then_hang(token, query, on_scope_leak=None):
        entered.append(query)
        on_scope_leak()
        observed.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(notion, "search", leak_then_hang)
    task = asyncio.create_task(service.search("notion", "first"))
    try:
        await asyncio.wait_for(observed.wait(), _WAIT_S)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        await _drain(task)
    assert len(_unconfirmed(tmp_path)) == 1
    with pytest.raises(CollectionError) as refused:
        await service.search("notion", "second")
    assert refused.value.code == "unsupported_scope" and entered == ["first"]


def test_a_leak_hidden_by_a_failing_teardown_is_still_blocked(monkeypatch, vault, tmp_path):
    # The real notion.search and _hits see the mixed-source reply; closing the client then
    # fails, and the error that escapes is a timeout, not the leak.
    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            raise httpx2.ReadTimeout("closing")

        async def list_tools(self, cursor=None):
            return SimpleNamespace(tools=[SimpleNamespace(name="notion-search")], next_cursor=None)

        async def call_tool(self, name, arguments):
            reply = {"type": "ai_search", "results": []}
            return SimpleNamespace(structured_content=reply, content=[], is_error=False)

    monkeypatch.setattr(notion, "Client", Client)
    monkeypatch.setattr(notion, "streamable_http_client", lambda *args, **kwargs: None)
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "c"})
    result = mcp_search("notion")
    assert result["code"] == "unsupported_scope"
    assert credentials.load("notion")["blocked"] is True
    assert len(_unconfirmed(tmp_path)) == 1


def test_a_record_that_cannot_be_cleared_refuses_the_next_search(
    monkeypatch, vault, tmp_path, caplog
):
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    real_unlink = credentials.Path.unlink

    def refuse(self, *args, **kwargs):
        if self.suffix == ".unconfirmed":
            raise PermissionError("unlink")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(credentials.Path, "unlink", refuse)
    assert mcp_search("notion")["results"]
    assert "next search on this connection will be refused" in caplog.text
    assert mcp_search("notion")["error"].startswith("memtomem cannot confirm")
    assert len(calls) == 1


def test_a_search_in_progress_elsewhere_is_reported_busy(monkeypatch, vault, tmp_path):
    # File-lock contention through a second handle in another thread; not a second process.
    assert credentials._SEARCH_LOCK_TIMEOUT_S == 30.0  # the guide's "more than 30 seconds"
    monkeypatch.setattr(credentials, "_SEARCH_LOCK_TIMEOUT_S", 0.2)
    calls = notion_wire(monkeypatch)
    credentials.replace("notion", {"access_token": "testtoken"})
    held, release = threading.Event(), threading.Event()

    def hold():
        with portalocker.Lock(tmp_path / "collection-notion-search.lock", mode="a", timeout=1):
            held.set()
            release.wait(_WAIT_S)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(_WAIT_S)
        result = mcp_search("notion")
    finally:
        release.set()
        holder.join(_WAIT_S)
    assert result["code"] == "busy" and "search" in result["error"]
    assert calls == []


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"ok": True}, None),
        ({"ok": True, "results": {}}, None),
        ({"ok": True, "results": {"messages": None}}, None),
        ({"ok": True, "results": "x"}, "invalid_response"),
        ({"ok": True, "results": {"messages": "x"}}, "invalid_response"),
    ],
)
def test_slack_empty_reply_shapes(monkeypatch, vault, body, code):
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=body))
    credentials.replace("slack", {"access_token": "xoxp-test"})
    cli_result = run_cli("search", "slack", QUERY, "--json")
    for result in (json.loads(cli_result.stdout), mcp_search("slack")):
        if code:
            assert result["code"] == code
        else:
            assert result == {"collection": "slack", "results": []}
    assert cli_result.exit_code == (1 if code else 0)


def test_late_block_on_a_replaced_connection_leaves_the_new_one_alone(monkeypatch, vault):
    credentials.replace("notion", {"access_token": "testtoken", "client_id": "a"})
    newer = {"access_token": "newer", "client_id": "b"}

    async def leak_after_reconnect(token, query, on_scope_leak=None):
        credentials.replace("notion", newer)
        raise notion.ScopeLeak()

    monkeypatch.setattr(notion, "search", leak_after_reconnect)
    result = mcp_search("notion")
    assert result["code"] == "unsupported_scope"
    assert "left unchanged" in result["error"]
    assert credentials.load("notion") == newer


def test_failed_replacement_restores_the_previous_credential(monkeypatch, vault):
    credentials.replace("notion", {"access_token": "working"})
    calls = []

    class DeleteThenFail:
        # keyring's macOS backend removes the item before adding the replacement.
        def get_password(self, service, name):
            return vault.get(name)

        def set_password(self, service, name, data):
            calls.append(data)
            vault.pop(name, None)
            if len(calls) == 1:
                raise RuntimeError("SecItemAdd failed")
            vault[name] = data

    monkeypatch.setattr(credentials, "_backend", DeleteThenFail)
    with pytest.raises(CollectionError) as refused:
        credentials.replace("notion", {"access_token": "replacement"})
    assert refused.value.code == "keyring_unavailable"
    assert credentials.load("notion") == {"access_token": "working"}


def test_failed_notification_does_not_mask_the_tool_error(monkeypatch, vault):
    notion_wire(
        monkeypatch,
        notification_status=400,
        tool_error={"code": "rate_limited", "retry_after_seconds": 17},
    )
    credentials.replace("notion", {"access_token": "testtoken"})
    result = mcp_search("notion")
    assert result["code"] == "rate_limited" and result["retry_after"] == "17"


def test_missing_slack_scope_is_named(monkeypatch, vault):
    def handle(req):
        if req.url.path == "/api/auth.test":
            return httpx.Response(
                200, json={"ok": True}, headers={"x-oauth-scopes": "identify,search:read"}
            )
        body = {"ok": False, "error": "missing_scope", "provided": "identify,<b>x</b>,search:read"}
        return httpx.Response(200, json=body)

    mock_http(monkeypatch, handle)
    with pytest.raises(CollectionError) as refused:
        asyncio.run(service.connect("slack", "xoxp-valid"))
    assert refused.value.code == "permission_denied"
    assert "search:read.public" in str(refused.value)
    assert "(granted: identify, search:read)" in str(refused.value)
    credentials.replace("slack", {"access_token": "xoxp-test"})
    result = mcp_search("slack")
    assert result["code"] == "permission_denied"
    assert "(granted: identify, search:read)" in result["error"] and "<b>" not in result["error"]


def test_every_sdk_logger_is_silenced_during_a_notion_search():
    from mcp.client import session

    # The session module logs as "client", not under its module path.
    assert logging.getLogger("client") in notion.SDK_LOGGERS
    assert session.logger in notion.SDK_LOGGERS
    record = logging.LogRecord("client", logging.WARNING, __file__, 1, QUERY, None, None)
    token = notion._searching.set(True)
    try:
        assert not any(sdk.filter(record) for sdk in notion.SDK_LOGGERS)
    finally:
        notion._searching.reset(token)
    assert all(sdk.filter(record) for sdk in notion.SDK_LOGGERS)


def test_token_shaped_values_are_not_echoed_as_scopes(monkeypatch, vault):
    body = {
        "ok": False,
        "error": "missing_scope",
        "provided": "identify,xoxp-test,xoxe.xoxp-1-a,chat:write",
    }
    mock_http(monkeypatch, lambda _: httpx.Response(200, json=body))
    credentials.replace("slack", {"access_token": "xoxp-test"})
    error = mcp_search("slack")["error"]
    assert "(granted: identify, chat:write)" in error and "xox" not in error


@pytest.mark.parametrize("error", [TimeoutError("body"), OSError("body")])
def test_errors_under_the_lock_are_not_lock_errors(vault, error):
    with pytest.raises(type(error)) as caught:
        with credentials.change_lock("slack"):
            raise error
    assert caught.value is error


def test_failed_release_does_not_fail_a_finished_change(monkeypatch, vault, caplog):
    def refused(*args):
        raise portalocker.LockException("unlock refused")

    credentials.replace("slack", {"access_token": "xoxp-test"})
    monkeypatch.setattr(portalocker, "unlock", refused)
    credentials.disconnect("slack")
    assert vault == {}
    assert "collection credential lock" in caplog.text


def test_runtime_dir_timeout_is_not_reported_busy(monkeypatch, vault):
    def unreachable():
        raise OSError(errno.ETIMEDOUT, "timed out")

    monkeypatch.setattr(credentials, "ensure_runtime_dir", unreachable)
    with pytest.raises(CollectionError) as caught:
        credentials.disconnect("slack")
    assert caught.value.code == "runtime_unavailable"


_WAIT_S = 10


def test_held_lock_is_reported_busy(monkeypatch, vault, tmp_path):
    monkeypatch.setattr(credentials, "_LOCK_TIMEOUT_S", 0.2)
    held, release = threading.Event(), threading.Event()

    # Another thread holds the lock and lets go on its own, so a contender that blocks
    # instead of polling fails this test rather than hanging it.
    def hold():
        with portalocker.Lock(tmp_path / "collection-slack.lock", mode="a", timeout=1):
            held.set()
            release.wait(_WAIT_S)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(_WAIT_S)
        with pytest.raises(CollectionError) as caught:
            credentials.disconnect("slack")
    finally:
        release.set()
        holder.join(_WAIT_S)
    assert caught.value.code == "busy"


def test_refused_lock_is_not_reported_busy(monkeypatch, vault):
    calls = []

    def refused(*args):
        calls.append(args)
        # The shape portalocker's POSIX backend raises for a refused lock.
        cause = OSError(errno.ENOLCK, "No locks available")
        raise portalocker.LockException(cause, str(cause)) from cause

    monkeypatch.setattr(portalocker, "lock", refused)
    with pytest.raises(CollectionError) as caught:
        credentials.disconnect("slack")
    assert caught.value.code == "runtime_unavailable"
    assert "in progress" not in str(caught.value)
    assert len(calls) == 1


def _overlap_refresh(monkeypatch, pause, second):
    """Run a Notion refresh, pause it at *pause*, and run *second* meanwhile.

    *pause* is "token" (inside the token request) or "save" (at the credential write): the
    two ends of the section one lock must cover. *second* starts once the refresh is paused,
    and the refresh is released only after *second* has met the held lock or finished.
    Returns (token request count, refresh result, *second*'s result).
    """
    expired = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "c"}
    credentials.replace("notion", expired)
    paused, gate = threading.Event(), threading.Event()
    b_contended, b_done = threading.Event(), threading.Event()
    requests = []

    def hold(point):
        if point == pause and threading.current_thread().name == "first":
            paused.set()
            if not gate.wait(_WAIT_S):
                raise AssertionError("the refresh was never released")

    def token(request):
        requests.append(request)
        hold("token")
        return httpx.Response(
            200,
            json={
                "access_token": "new",
                "token_type": "bearer",
                "refresh_token": "two",
                "expires_in": 3600,
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(token), **kwargs)
    )
    real_save = credentials.save

    def save(*args):
        hold("save")
        return real_save(*args)

    monkeypatch.setattr(credentials, "save", save)
    real_lock = portalocker.lock

    def lock(*args):
        try:
            return real_lock(*args)
        except portalocker.AlreadyLocked:
            if threading.current_thread().name == "second":
                b_contended.set()
            raise

    monkeypatch.setattr(portalocker, "lock", lock)
    results, errors = {}, []

    def run(name, fn, done=None):
        try:
            results[name] = fn()
        except BaseException as exc:
            errors.append(exc)
        finally:
            if done is not None:
                done.set()

    first = threading.Thread(
        target=run,
        args=("first", lambda: notion_auth.usable_record(expired)),
        name="first",
        daemon=True,
    )
    other = threading.Thread(
        target=run, args=("second", second, b_done), name="second", daemon=True
    )
    started = []
    try:
        first.start()
        started.append(first)
        assert paused.wait(_WAIT_S), "the refresh never reached its pause point"
        other.start()
        started.append(other)
        deadline = time.monotonic() + _WAIT_S
        while not (b_contended.is_set() or b_done.is_set()):
            assert time.monotonic() < deadline, "the second call neither waited nor finished"
            b_done.wait(0.01)
    finally:
        gate.set()
        for thread in started:
            thread.join(credentials._LOCK_TIMEOUT_S + _WAIT_S)
        assert not any(thread.is_alive() for thread in started)
    if errors:
        raise errors[0]
    assert b_contended.is_set(), "the second call was never held by the refresh's lock"
    return len(requests), results["first"], results["second"]


@pytest.mark.parametrize("pause", ["token", "save"])
def test_overlapping_refreshes_send_one_token_request(monkeypatch, vault, pause):
    expired = {"access_token": "old", "expires_at": 1, "refresh_token": "one", "client_id": "c"}
    count, first, second = _overlap_refresh(
        monkeypatch, pause, lambda: notion_auth.usable_record(expired)
    )
    assert count == 1
    assert first["access_token"] == second["access_token"] == "new"
    assert credentials.load("notion")["refresh_token"] == "two"


@pytest.mark.parametrize("pause", ["token", "save"])
def test_reconnect_during_a_refresh_is_kept(monkeypatch, vault, pause):
    other = {"access_token": "reconnected", "refresh_token": "r", "client_id": "d"}
    count, first, _ = _overlap_refresh(
        monkeypatch, pause, lambda: credentials.replace("notion", other)
    )
    assert count == 1 and first["access_token"] == "new"
    assert credentials.load("notion") == other


@pytest.mark.parametrize("pause", ["token", "save"])
def test_disconnect_during_a_refresh_is_kept(monkeypatch, vault, pause):
    count, first, _ = _overlap_refresh(monkeypatch, pause, lambda: credentials.disconnect("notion"))
    assert count == 1 and first["access_token"] == "new"
    assert credentials.load("notion") is None


def test_a_read_during_a_replacement_waits_for_it(monkeypatch, vault):
    # keyring's macOS backend deletes the Keychain item and then adds the new one; a read
    # in between must wait for the replacement instead of reporting no connection.
    old, new = {"access_token": "old"}, {"access_token": "new"}
    credentials.replace("notion", old)
    emptied, resume, contended = threading.Event(), threading.Event(), threading.Event()

    class DeleteThenAdd:
        def get_password(self, service, name):
            return vault.get(name)

        def set_password(self, service, name, data):
            vault.pop(name, None)
            if threading.current_thread().name == "writer":
                emptied.set()
                if not resume.wait(_WAIT_S):
                    raise AssertionError("the replacement was never released")
            vault[name] = data

    monkeypatch.setattr(credentials, "_backend", DeleteThenAdd)
    real_lock = portalocker.lock

    def lock(*args):
        try:
            return real_lock(*args)
        except portalocker.AlreadyLocked:
            if threading.current_thread().name == "reader":
                contended.set()
            raise

    monkeypatch.setattr(portalocker, "lock", lock)
    results, errors = {}, []
    read = threading.Event()

    def run(name, fn):
        try:
            results[name] = fn()
        except BaseException as exc:
            errors.append(exc)
        finally:
            if name == "reader":
                read.set()

    writer = threading.Thread(
        target=run,
        args=("writer", lambda: credentials.replace("notion", new)),
        name="writer",
        daemon=True,
    )
    reader = threading.Thread(
        target=run, args=("reader", lambda: credentials.load("notion")), name="reader", daemon=True
    )
    started = []
    try:
        writer.start()
        started.append(writer)
        assert emptied.wait(_WAIT_S), "the replacement never removed the old item"
        reader.start()
        started.append(reader)
        deadline = time.monotonic() + _WAIT_S
        while not (contended.is_set() or read.is_set()):
            assert time.monotonic() < deadline, "the read neither waited nor finished"
            read.wait(0.01)
    finally:
        resume.set()
        for thread in started:
            thread.join(credentials._LOCK_TIMEOUT_S + _WAIT_S)
        assert not any(thread.is_alive() for thread in started)
    if errors:
        raise errors[0]
    assert results["reader"] == new
    assert contended.is_set(), "the read was never held by the replacement's lock"


@pytest.mark.parametrize(
    ("lock_state", "code"), [("held", "busy"), ("refused", "runtime_unavailable")]
)
def test_an_absent_credential_reports_why_it_could_not_be_confirmed(
    monkeypatch, vault, tmp_path, lock_state, code
):
    # Reporting not_connected here would be the false negative a replacement in progress
    # causes, so a miss that cannot be confirmed under the lock says why.
    monkeypatch.setattr(credentials, "_LOCK_TIMEOUT_S", 0.2)
    if lock_state == "refused":

        def refused(*args):
            cause = OSError(errno.ENOLCK, "No locks available")
            raise portalocker.LockException(cause, str(cause)) from cause

        monkeypatch.setattr(portalocker, "lock", refused)
        expected = {"slack": code, "notion": code}
        rows = json.loads(run_cli("list", "--json").stdout)["collections"]
        assert {row["collection"]: row["status"] for row in rows} == expected
        assert mcp_search("slack")["code"] == code
        return
    held, release = threading.Event(), threading.Event()

    def hold():
        with portalocker.Lock(tmp_path / "collection-slack.lock", mode="a", timeout=1):
            held.set()
            release.wait(_WAIT_S)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(_WAIT_S)
        rows = json.loads(run_cli("list", "--json").stdout)["collections"]
        search = mcp_search("slack")
    finally:
        release.set()
        holder.join(_WAIT_S)
    assert {row["collection"]: row["status"] for row in rows} == {
        "slack": code,
        "notion": "not_connected",
    }
    assert search["code"] == code


def test_reads_under_the_lock_do_not_take_it_again(monkeypatch, vault):
    # The file lock is not re-entrant in one process: a second acquire would report busy.
    monkeypatch.setattr(credentials, "_LOCK_TIMEOUT_S", 0.2)
    assert credentials.block("notion", {"access_token": "gone"}) is False
    expired = {"access_token": "old", "expires_at": 1, "refresh_token": "r", "client_id": "c"}
    with pytest.raises(CollectionError) as refused:
        notion_auth.usable_record(expired)
    assert refused.value.code == "not_connected"


def test_a_present_credential_is_read_without_the_lock(monkeypatch, vault):
    credentials.replace("slack", {"access_token": "xoxp-test"})

    def unusable():
        raise PermissionError("runtime dir")

    monkeypatch.setattr(credentials, "ensure_runtime_dir", unusable)
    assert credentials.load("slack") == {"access_token": "xoxp-test"}


async def test_search_lock_recreates_removed_runtime_dir_with_owner_only_mode():
    rt = ensure_runtime_dir()
    # Hold only the in-process guard the search lock waits on first, so no lock
    # file is open while the directory is removed: Windows cannot delete an open
    # file, and an empty directory is what a removal during this wait leaves.
    guard = _atomic._intra_async_lock_for(rt / "collection-notion-search.lock")

    async def wait_and_lock() -> None:
        async with credentials.search_lock("notion"):
            pass

    await guard.acquire()
    waiter = None
    old_umask = os.umask(0o022)
    try:
        waiter = asyncio.create_task(wait_and_lock())
        await asyncio.sleep(0.05)
        assert not waiter.done()
        assert list(rt.iterdir()) == []
        rt.rmdir()
        guard.release()
        await asyncio.wait_for(waiter, _WAIT_S)
    finally:
        if guard.locked():
            guard.release()
        await _drain(waiter)
        os.umask(old_umask)

    assert validate_runtime_dir(rt)
    if os.name != "nt":
        assert stat.S_IMODE(rt.stat().st_mode) == 0o700
    assert ensure_runtime_dir() == rt


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
async def test_search_lock_refuses_runtime_dir_corrupted_during_wait():
    rt = runtime_dir()
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with credentials.search_lock("notion"):
            entered.set()
            await release.wait()

    async def wait_and_lock() -> None:
        async with credentials.search_lock("notion"):
            pass

    holder = asyncio.create_task(hold())
    waiter = None
    try:
        await asyncio.wait_for(entered.wait(), _WAIT_S)
        waiter = asyncio.create_task(wait_and_lock())
        await asyncio.sleep(0.05)
        assert not waiter.done()
        os.chmod(rt, 0o755)
        release.set()
        await asyncio.wait_for(holder, _WAIT_S)
        with pytest.raises(CollectionError) as caught:
            await asyncio.wait_for(waiter, _WAIT_S)
        assert caught.value.code == "runtime_unavailable"
    finally:
        release.set()
        await _drain(waiter, holder)
        if rt.exists():
            os.chmod(rt, 0o700)


def test_change_lock_creates_missing_runtime_dir_with_owner_only_mode():
    rt = runtime_dir()
    assert not rt.exists()
    old_umask = os.umask(0o022)
    try:
        with credentials.change_lock("slack"):
            pass
    finally:
        os.umask(old_umask)

    assert validate_runtime_dir(rt)
    if os.name != "nt":
        assert stat.S_IMODE(rt.stat().st_mode) == 0o700
    assert ensure_runtime_dir() == rt


@pytest.mark.parametrize("kind", ["change", "search"])
async def test_collection_locks_do_not_mkdir_missing_parent(monkeypatch, tmp_path, kind):
    missing = tmp_path / "missing-runtime-dir"
    monkeypatch.setattr(credentials, "runtime_dir", lambda: missing)
    monkeypatch.setattr(credentials, "ensure_runtime_dir", lambda: missing)

    with pytest.raises(CollectionError) as caught:
        if kind == "change":
            with credentials.change_lock("slack"):
                pass
        else:
            async with credentials.search_lock("notion"):
                pass

    assert caught.value.code == "runtime_unavailable"
    assert not missing.exists()
