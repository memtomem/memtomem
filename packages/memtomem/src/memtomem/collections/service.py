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
            from memtomem.collections import notion, notion_auth

            token = await asyncio.to_thread(notion_auth.access_token, record)
            try:
                hits = await notion.search(token, query)
            except notion.ScopeLeak:
                # The query already reached a mixed-source search; stop the next one before
                # it is sent instead of refusing every search only after the fact.
                await asyncio.to_thread(credentials.block, collection, record)
                raise credentials.blocked_error() from None
    return search_payload(collection, hits)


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
