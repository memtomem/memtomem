"""Read-only external collection operations shared by CLI and MCP."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager

import httpx

from memtomem.collections import credentials
from memtomem.collections.common import NAMES, CollectionError, invalid_response, search_payload


@contextmanager
def _provider_errors():
    # No upstream bodies, query text, excerpts or credentials in logs/error output.
    try:
        yield
    except CollectionError:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise CollectionError("timeout", "The collection request timed out.") from None
    except (OSError, httpx.HTTPError):
        raise CollectionError(
            "provider_error", "Could not reach the collection provider."
        ) from None
    # Deeply nested JSON raises RecursionError, out-of-range numbers OverflowError.
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        raise invalid_response() from None


def _validate_name(name: str) -> None:
    if name not in NAMES:
        raise CollectionError("unknown_collection", "Choose the slack or notion collection.")


async def list_collections() -> dict:
    items = []
    for name in NAMES:
        try:
            record = await asyncio.to_thread(credentials.load, name)
            if record is None:
                status = "not_connected"
            else:
                status = "unsupported_scope" if record.get("blocked") else "connected"
        except CollectionError as exc:
            status = exc.code
        items.append({"collection": name, "status": status})
    return {"collections": items}


async def search(collection: str, query: str) -> dict:
    _validate_name(collection)
    if not isinstance(query, str) or not query.strip():
        raise CollectionError("invalid_query", "Supply a non-empty search query.")
    record = await asyncio.to_thread(credentials.load, collection)
    if record is None:
        raise CollectionError("not_connected", f"Run mm collection connect {collection} first.")
    if record.get("blocked"):
        raise credentials.blocked_error()
    with _provider_errors():
        if collection == "slack":
            from memtomem.collections import slack

            hits = await slack.search(record["access_token"], query)
        else:
            hits = await _search_notion(query)
    return search_payload(collection, hits)


async def _search_notion(query: str) -> list:
    from memtomem.collections import notion, notion_auth

    # One search at a time across the CLI and MCP: a search reads the stored connection
    # only after the one before it recorded its outcome.
    async with credentials.search_lock("notion"):
        record = await asyncio.to_thread(credentials.load, "notion")
        if record is None:
            raise CollectionError("not_connected", "Run mm collection connect notion first.")
        if record.get("blocked"):
            raise credentials.blocked_error()
        # A reconnect can land between the load above and this refresh; act on the
        # connection that actually searches, not the one first read. A connection an
        # earlier search left unconfirmed is refused here before a refresh, and below
        # before a search.
        searched = await asyncio.to_thread(notion_auth.usable_record, record)
        # Before anything is sent: a search whose outcome is never recorded (the process
        # dies) or that searches outside Notion leaves this behind, and it refuses the
        # next search even when the block below cannot be saved.
        credentials.begin_search("notion", searched)
        leaked = False

        def observed_leak() -> None:
            nonlocal leaked
            leaked = True

        try:
            return await notion.search(searched["access_token"], query, on_scope_leak=observed_leak)
        except Exception as exc:
            if not (leaked or isinstance(exc, notion.ScopeLeak)):
                raise
            leaked = True
            raise await _block_after_leak(searched) from None
        finally:
            # A result that was not seen (timeout, provider error, cancellation) blocks
            # nothing, as before. After a leak the record stays, cancelled or not.
            if not leaked:
                credentials.end_search("notion", searched)


async def _block_after_leak(searched: dict) -> CollectionError:
    # The query already reached a mixed-source search; flag the stored connection too, so
    # that mm collection list reports it.
    try:
        if not await asyncio.to_thread(credentials.block, "notion", searched):
            return CollectionError(
                "unsupported_scope",
                "This search ran outside Notion. The connection it used was replaced or "
                "removed meanwhile; the connection now stored was left unchanged.",
            )
    except CollectionError:
        # Still report the scope: the caller must learn the query left Notion.
        return CollectionError(
            "unsupported_scope",
            "This connection searched outside Notion. Further searches on it are refused, "
            "but the block could not be saved in the credential store, so mm collection "
            "list may still show it as connected. Reconnect a personal Notion workspace "
            "with mm collection connect notion.",
        )
    return credentials.blocked_error()


async def connect(collection: str, slack_token: str | None = None) -> None:
    _validate_name(collection)
    with _provider_errors():
        if collection == "slack":
            from memtomem.collections import slack

            token = (slack_token or "").strip()
            await slack.verify(token)
            record = {"access_token": token}
        else:
            from memtomem.collections import notion, notion_auth

            record = await notion_auth.authorize()
            # Only a verified workspace-only connection may replace a working one.
            await notion.search(record["access_token"], "memtomem connection check")
        await asyncio.to_thread(credentials.replace, collection, record)
