"""Tools: mem_scratch_set, mem_scratch_get, mem_scratch_promote."""

from __future__ import annotations

import asyncio
import logging

import anyio

from memtomem.server import mcp
from memtomem.server.context import CtxType, _get_app_initialized
from memtomem.server.error_handler import tool_handler
from memtomem.server.tool_registry import register

logger = logging.getLogger(__name__)


class _ScratchClaimLost(Exception):
    """The scratch key was claimed, promoted, replaced, or deleted before append."""


def _scratch_unavailable_message(
    key: str, entry: dict | None, *, changed: bool = False
) -> str | None:
    """Return a refusal string when ``entry`` cannot be promoted, or ``None``."""
    if entry is None:
        return f"Key '{key}' not found in working memory."
    if entry.get("promoted"):
        # Promoted means its body is already in a memory file — also after an
        # append the indexer refused. Appending it again would duplicate it.
        return (
            f"Error: '{key}' was already promoted to long-term memory; nothing was "
            "written. Its entry is in the memory file it was promoted to."
        )
    if entry.get("claimed"):
        return f"Error: promotion of '{key}' is already in progress; nothing was written."
    if changed:
        return (
            f"Error: '{key}' changed while it was being promoted; nothing was written. "
            "Promote it again."
        )
    return None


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
    from memtomem.server.tools.memory_crud import _mem_add_core

    app = await _get_app_initialized(ctx)
    entry = await app.storage.scratch_get(key)
    unavailable = _scratch_unavailable_message(key, entry)
    if unavailable is not None:
        return unavailable
    assert entry is not None

    # Save to long-term through the core ``mem_add`` wraps, so a refusal (an
    # excluded target #2488, a namespace mix, the redaction guard) is told apart
    # from a save: nothing was written, so the entry must not be marked promoted.
    from memtomem.indexing.engine import PrivacyRejection

    claim_token: str | None = None
    appended: list[str] = []

    async def claim_before_write() -> None:
        nonlocal claim_token
        token = await app.storage.scratch_claim(key, expected_value=entry["value"])
        if token is None:
            raise _ScratchClaimLost
        claim_token = token

    async def release_if_claimed() -> None:
        if claim_token is not None:
            try:
                await app.storage.scratch_release(key, token=claim_token)
            except Exception:
                logger.warning("could not release scratch claim for key %r", key, exc_info=True)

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
            before_append=claim_before_write,
            on_appended=appended.append,
        )
    except _ScratchClaimLost:
        current = await app.storage.scratch_get(key)
        return _scratch_unavailable_message(key, current, changed=True) or (
            f"Error: '{key}' could not be claimed for promotion; nothing was written."
        )
    except PrivacyRejection as exc:
        if exc.mutation_outcome != "appended":
            with anyio.CancelScope(shield=True):
                await release_if_claimed()
            raise
        # In the file, unindexed: marked promoted so a retry cannot append it twice.
        await app.storage.scratch_promote(key, expected_value=entry["value"])
        return exc.mutation_detail("mem_scratch_promote", outcome="appended", surface="mcp")
    except (Exception, asyncio.CancelledError):
        with anyio.CancelScope(shield=True):
            if appended:
                # The entry already landed on disk; mark it promoted even under
                # MCP's repeating cancel scope so a retry cannot append it twice.
                try:
                    await app.storage.scratch_promote(key, expected_value=entry["value"])
                except Exception:
                    logger.warning("could not mark scratch key %r promoted", key, exc_info=True)
            else:
                await release_if_claimed()
        raise
    if stats is None:
        await release_if_claimed()
        return result

    # Mark as promoted
    # Only the value that was written: an entry replaced meanwhile keeps its own
    # promotable state (``scratch_set`` cleared it).
    await app.storage.scratch_promote(key, expected_value=entry["value"])

    return f"Promoted '{key}' to long-term memory.\n{result}"
