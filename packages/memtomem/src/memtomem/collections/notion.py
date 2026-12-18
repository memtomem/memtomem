"""Search workspace content through the user's personal Notion MCP connection."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextvars import ContextVar

import httpx2
from mcp import Client
from mcp.client import client as _sdk_client
from mcp.client import session as _sdk_session
from mcp.client import streamable_http as _sdk_http
from mcp.client.streamable_http import streamable_http_client
from mcp.shared import dispatcher as _sdk_dispatcher
from mcp.shared import jsonrpc_dispatcher as _sdk_jsonrpc

from memtomem.collections.common import CollectionError, Hit, check_status, invalid_response
from memtomem.collections.notion_auth import RESOURCE


# The SDK logs outgoing JSON-RPC messages and incoming SSE bodies at DEBUG.
# Transport tasks inherit this context. Other concurrent MCP sessions keep their logs.
_searching = ContextVar("notion_collection_search", default=False)


def _keep_other_sessions(_record: logging.LogRecord) -> bool:
    return not _searching.get()


# Attach to the SDK modules' own logger objects: their names do not follow the module
# path (mcp.client.session logs as "client"), so a list of names drifts silently.
SDK_LOGGERS = tuple(
    module.logger
    for module in (_sdk_http, _sdk_session, _sdk_client, _sdk_jsonrpc, _sdk_dispatcher)
)
for _logger in SDK_LOGGERS:
    _logger.addFilter(_keep_other_sessions)


_SCOPE_MESSAGE = (
    "This connection cannot guarantee Notion-only search. Connect a personal Notion workspace."
)


def _scope_error() -> CollectionError:
    return CollectionError("unsupported_scope", _SCOPE_MESSAGE)


class ScopeLeak(CollectionError):
    """Notion ran something other than a workspace search, after the query was sent."""

    def __init__(self) -> None:
        super().__init__("unsupported_scope", _SCOPE_MESSAGE)


def _hits(result) -> list[Hit]:
    data = result.structured_content
    if data is None:
        # Notion can return a JSON text block followed by a human-readable notice.
        for block in result.content:
            if block.type == "text":
                try:
                    data = json.loads(block.text)
                except ValueError:
                    continue
                except RecursionError:
                    raise invalid_response() from None
                if isinstance(data, dict):
                    break
    if result.is_error:
        if isinstance(data, dict):
            error = data.get("error", data)
            if isinstance(error, dict):
                status = error.get("status")
                mapped = {"rate_limited": 429, "unauthorized": 401, "restricted_resource": 403}
                if status not in (401, 403, 429):
                    code = error.get("code")
                    status = mapped.get(code) if isinstance(code, str) else None
                if status is not None:
                    wait = error.get("retry_after_seconds", error.get("retry_after", ""))
                    check_status(status, str(wait))
        raise CollectionError("provider_error", "Notion could not complete the search.")
    if not isinstance(data, dict):
        raise invalid_response()
    if data.get("type") != "workspace_search":
        raise ScopeLeak()
    if not isinstance(data.get("results"), list):
        raise invalid_response()
    hits = []
    for item in data["results"][:10]:
        if not isinstance(item, dict):
            raise invalid_response()
        title = item.get("title") or "Untitled page"
        hits.append(Hit.from_item("notion", title, item.get("url"), item.get("highlight")))
    return hits


async def _workspace_search(
    client, query: str, on_scope_leak: Callable[[], None] | None = None
) -> list[Hit]:
    # Selected/managed tool lists can expose the legacy mixed-source search even
    # under the name notion-search. Inspect the entire list before sending text.
    cursor = None
    names: set[str] = set()
    seen: set[str] = set()
    while True:
        page = await client.list_tools(cursor=cursor)
        names.update(tool.name for tool in page.tools)
        cursor = page.next_cursor
        if not cursor:
            break
        if cursor in seen:
            raise invalid_response()
        seen.add(cursor)
    if "notion-search" not in names or "notion-ai-search" in names:
        raise _scope_error()
    response = await client.call_tool("notion-search", search_arguments(query))
    try:
        return _hits(response)
    except ScopeLeak:
        # Tell the caller now: closing the client can still fail or be cancelled, and the
        # error that then escapes would hide that the query already left Notion.
        if on_scope_leak is not None:
            on_scope_leak()
        raise


# Notion's tools reference: a call that passes an exact filter "stays on Notion workspace
# search", where AI search would also reach connected sources. A catch-all creation date
# range is sent as a precaution, matching every page so the ordering is kept. Notion does
# not say which filters count as exact, and its effect on AI search is unverified, so the
# result type check is what this module relies on.
_WORKSPACE_ONLY_FILTER = {"created_date_range": {"start_date": "1970-01-01"}}


def search_arguments(query: str) -> dict:
    return {"query": query, "query_type": "internal", "filters": _WORKSPACE_ONLY_FILTER}


async def search(
    token: str, query: str, on_scope_leak: Callable[[], None] | None = None
) -> list[Hit]:
    """Search Notion workspace content.

    *on_scope_leak* is called, synchronously and before the connection is closed, when
    Notion answered with a search outside the workspace; :class:`ScopeLeak` is raised
    unless closing replaces it with another error.
    """
    # SDK transport failures may be wrapped in an exception group or converted to
    # an MCP error. Keep only the safe HTTP status from the actual request.
    failure: CollectionError | None = None

    def is_notification(request) -> bool:
        # The SDK tolerates a failed notification and carries on; its status must not
        # stand in for the result of the request that follows.
        try:
            message = json.loads(request.content)
        except (ValueError, RecursionError):
            return False
        return (
            isinstance(message, dict)
            and isinstance(message.get("method"), str)
            and message["method"].startswith("notifications/")
        )

    async def observe(response):
        nonlocal failure
        if (
            response.request.method == "POST"
            and response.status_code >= 400
            and not is_notification(response.request)
        ):
            try:
                check_status(response.status_code, response.headers.get("retry-after"))
            except CollectionError as exc:
                failure = exc

    context = _searching.set(True)
    try:
        async with (
            asyncio.timeout(20),
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {token}", "Cache-Control": "no-store"},
                trust_env=False,
                timeout=15,
                event_hooks={"response": [observe]},
            ) as http,
        ):
            async with Client(
                streamable_http_client(RESOURCE, http_client=http),
                mode="legacy",
                input_required_max_rounds=0,
            ) as client:
                return await _workspace_search(client, query, on_scope_leak)
    except Exception as exc:

        def leak(error: BaseException) -> ScopeLeak | None:
            if isinstance(error, BaseExceptionGroup):
                return next(filter(None, map(leak, error.exceptions)), None)
            return error if isinstance(error, ScopeLeak) else None

        # A sent query that ran outside Notion outranks an earlier HTTP error the SDK
        # tolerated (e.g. on a notification), or the caller would never block it.
        if scope_leak := leak(exc):
            raise scope_leak from None
        if failure is not None:
            raise failure from None

        # Task-group transports can nest exceptions raised by the caller.
        def classify(error: BaseException) -> CollectionError | None:
            if isinstance(error, BaseExceptionGroup):
                for child in error.exceptions:
                    if known := classify(child):
                        return known
            if isinstance(error, CollectionError):
                return error
            if isinstance(error, (TimeoutError, httpx2.TimeoutException)):
                return CollectionError("timeout", "Notion search timed out.")
            return None

        raise (
            classify(exc)
            or CollectionError("provider_error", "Could not reach the Notion search service.")
        ) from None
    finally:
        _searching.reset(context)
