"""Tools: mem_scratch_set, mem_scratch_get, mem_scratch_promote."""

from __future__ import annotations

import asyncio
import logging

from memtomem._settlement import settle_async_outcome
from memtomem.server import mcp
from memtomem.server.context import AppContext, CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register

logger = logging.getLogger(__name__)


@mcp.tool()
@tool_handler
@register("scratch")
async def mem_scratch_set(
    key: str,
    value: str,
    ttl_minutes: int | None = None,
    ctx: CtxType = None,
) -> str:
    """Store a value in working memory (scratchpad).

    Working memory is for temporary data during a task. Entries can
    have a TTL or be bound to the current session for auto-cleanup.

    Args:
        key: Unique key for this entry
        value: The value to store
        ttl_minutes: Auto-expire after this many minutes (omit for manual cleanup)
    """
    from datetime import datetime, timedelta, timezone

    if ttl_minutes is not None and ttl_minutes <= 0:
        return f"Error: ttl_minutes must be a positive number, got {ttl_minutes}."
    app = await _get_app_initialized(ctx)
    expires_at = None
    if ttl_minutes is not None and ttl_minutes > 0:
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat(
            timespec="seconds"
        )

    await app.storage.scratch_set(
        key, value, session_id=app.current_session_id, expires_at=expires_at
    )
    app.clear_scratch_uncertain(key)

    parts = [f"Stored: {key}"]
    if ttl_minutes:
        parts.append(f" (expires in {ttl_minutes}m)")
    if app.current_session_id:
        parts.append(f" [session: {app.current_session_id[:8]}...]")
    return "".join(parts)


@mcp.tool()
@tool_handler
@register("scratch")
async def mem_scratch_get(
    key: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Retrieve a value from working memory, or list all entries if no key given.

    Args:
        key: The key to look up. Omit to list all entries.
    """
    app = await _get_app_initialized(ctx)

    if key is None:
        entries = await app.storage.scratch_list(session_id=app.current_session_id)
        if not entries:
            return "Working memory is empty."
        lines = [f"Working memory: {len(entries)} entries\n"]
        for e in entries:
            ttl = f" (expires: {e['expires_at']})" if e.get("expires_at") else ""
            promoted = " [promoted]" if e.get("promoted") else ""
            preview = e["value"][:60].replace("\n", " ")
            lines.append(f"  {e['key']}: {preview}...{ttl}{promoted}")
        return "\n".join(lines)

    entry = await app.storage.scratch_get(key)
    if entry is None:
        return f"Key '{key}' not found in working memory."

    parts = [f"**{entry['key']}**: {entry['value']}"]
    if entry.get("expires_at"):
        parts.append(f"\nExpires: {entry['expires_at']}")
    if entry.get("promoted"):
        parts.append("\n(promoted to long-term memory)")
    return "\n".join(parts)


@mcp.tool()
@tool_handler
@register("scratch")
async def mem_scratch_promote(
    key: str,
    title: str | None = None,
    tags: list[str] | None = None,
    file: str | None = None,
    ctx: CtxType = None,
) -> str:
    """Promote a working memory entry to long-term memory.

    Saves the entry via mem_add and marks it as promoted in the scratchpad.

    Args:
        key: The working memory key to promote
        title: Optional title for the long-term entry
        tags: Optional tags
        file: Target file for the entry
    """
    app = await _get_app_initialized(ctx)
    entry = await app.storage.scratch_get(key)
    if entry is None:
        return _not_found(key)
    refusal = _unpromotable(app, key, entry)
    if refusal is not None:
        return refusal

    # Held from the read under it to the last mark (#4259): a second promote of
    # this key waits here, then reads what this one left, rather than appending
    # the same body while this append is still running. The lock is referenced
    # here for as long as it is held (the registry keeps weak references). Keyed
    # by the row's own key, as stored: ``mem_do`` can pass ``1`` where another
    # caller passes ``"1"``, and SQLite reads both as the same row.
    lock = app.get_scratch_key_lock(entry["key"])
    async with lock:
        if app.is_scratch_value_uncertain(entry["key"], entry["value"]):
            return _uncertain_promote_refusal(key)
        current = await app.storage.scratch_get(key)
        if current is None:
            return _not_found(key)
        refusal = _unpromotable(app, key, current)
        if refusal is not None:
            return refusal
        if current["value"] != entry["value"]:
            # Replaced while this call waited: the caller asked to promote the
            # value it saw, under its title, tags and file, not the new one.
            return (
                f"Error: '{key}' changed while this call waited; nothing was written. "
                "Promote it again."
            )
        return await _promote_held(app, key, entry, title=title, tags=tags, file=file, ctx=ctx)


def _not_found(key: str) -> str:
    return f"Key '{key}' not found in working memory."


def _uncertain_promote_refusal(key: str) -> str:
    return (
        f"Error: '{key}' may already have been written to long-term memory, and its "
        "scratchpad entry could not be marked promoted because the database writer "
        "stayed busy; nothing was written. Inspect the memory file before retrying "
        "or delete the scratch entry."
    )


def _unpromotable(app: AppContext, key: str, entry: dict) -> str | None:
    """The reply for an entry that cannot be promoted, or ``None``."""
    if entry.get("promoted"):
        # Promoted means its body is already in a memory file — also after an
        # append the indexer refused. Appending it again would duplicate it.
        return (
            f"Error: '{key}' was already promoted to long-term memory; nothing was "
            "written. Its entry is in the memory file it was promoted to."
        )
    if app.is_scratch_value_uncertain(entry["key"], entry["value"]):
        return _uncertain_promote_refusal(key)
    return None


async def _mark_promoted_settled(
    app: AppContext, key: str, row_key: str, value: str
) -> tuple[bool, BaseException | None, asyncio.CancelledError | None]:
    """Mark ``key`` promoted under settlement; record uncertain state on failure."""
    outcome = await settle_async_outcome(
        f"mark scratch key {key!r} promoted",
        app.storage.scratch_promote(key, expected_value=value),
    )
    if not outcome.ok:
        logger.warning("could not mark scratch key %r promoted", key, exc_info=outcome.error)
        app.mark_scratch_uncertain(row_key, value)
        return False, outcome.error, outcome.cancelled
    return True, None, outcome.cancelled


async def _promote_held(
    app: AppContext,
    key: str,
    entry: dict,
    *,
    title: str | None,
    tags: list[str] | None,
    file: str | None,
    ctx: CtxType,
) -> str:
    """Append ``entry`` and mark it promoted; the caller holds the key's lock."""
    from memtomem.errors import TransactionOwnedError
    from memtomem.server.tools.memory_crud import _mem_add_core

    # Save to long-term through the core ``mem_add`` wraps, so a refusal (an
    # excluded target #2488, a namespace mix, the redaction guard) is told apart
    # from a save: nothing was written, so the entry must not be marked promoted.
    from memtomem.indexing.engine import PrivacyRejection

    appended: list[str] = []
    try:
        result, stats = await _mem_add_core(
            content=entry["value"],
            title=title or key,
            tags=tags,
            file=file,
            namespace=None,
            template=None,
            ctx=ctx,
            event_type="scratch_promote",
            on_appended=appended.append,
        )
    except PrivacyRejection as exc:
        if exc.mutation_outcome != "appended":
            raise
        # In the file, unindexed: marked promoted so a retry cannot append it twice.
        ok, mark_err, cancelled = await _mark_promoted_settled(
            app, key, entry["key"], entry["value"]
        )
        if cancelled is not None:
            raise cancelled
        detail = exc.mutation_detail("mem_scratch_promote", outcome="appended", surface="mcp")
        if not ok:
            if not isinstance(mark_err, TransactionOwnedError):
                assert mark_err is not None
                raise mark_err
            detail += (
                " The scratch entry could not be marked promoted because the database "
                "writer stayed busy; do not promote it again, or it will be appended "
                "a second time."
            )
        return detail
    except (Exception, asyncio.CancelledError):
        if appended:
            # The entry already landed on disk; settle the mark under shield so
            # neither MCP's repeating cancel scope nor repeated Task.cancel()
            # interrupts it (#4275), and mark uncertain if the writer stayed busy.
            await _mark_promoted_settled(app, key, entry["key"], entry["value"])
        raise
    if stats is None:
        return result

    # Mark as promoted
    # Only the value that was written: an entry replaced meanwhile keeps its own
    # promotable state (``scratch_set`` cleared it).
    ok, mark_err, cancelled = await _mark_promoted_settled(app, key, entry["key"], entry["value"])
    if cancelled is not None:
        raise cancelled
    if not ok:
        if not isinstance(mark_err, TransactionOwnedError):
            assert mark_err is not None
            raise mark_err
        return (
            f"Promoted '{key}' to long-term memory, but the scratchpad entry could not "
            "be marked promoted because the database writer stayed busy; do not promote "
            f"it again, or it will be appended a second time.\n{result}"
        )

    return f"Promoted '{key}' to long-term memory.\n{result}"
