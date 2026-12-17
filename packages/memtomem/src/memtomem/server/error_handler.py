"""Shared error-handling decorator for MCP tool functions."""

from __future__ import annotations

import functools
import logging

from memtomem.errors import (
    ChunkingError,
    ConfigError,
    EmbeddingError,
    IndexingError,
    Mem2MemError,
    PermanentError,
    ProjectContextUnresolved,
    ProjectDirUnavailable,
    RetryableError,
    StorageError,
)

logger = logging.getLogger(__name__)

# Exceptions whose message is clear enough to surface directly.
_KNOWN_EXCEPTIONS = (
    ValueError,
    StorageError,
    EmbeddingError,
    IndexingError,
    ChunkingError,
    ConfigError,
    ProjectContextUnresolved,
    ProjectDirUnavailable,
    KeyError,
    FileNotFoundError,
    TypeError,
    ConnectionError,
    TimeoutError,
    PermissionError,
)


def public_error_text(exc: Exception) -> str:
    """The text :func:`tool_handler` shows a caller for ``exc``, without its prefix.

    ``public_message`` stands in for ``str(exc)`` when a ``Mem2MemError`` has
    one; a type that is neither retryable, permanent nor known is wrapped as
    an internal error naming its class. For a tool that reports a failure
    inside its own reply instead of letting it reach the decorator.
    """
    msg = exc.public_message if isinstance(exc, Mem2MemError) and exc.public_message else str(exc)
    if isinstance(exc, (RetryableError, PermanentError, *_KNOWN_EXCEPTIONS)):
        return msg
    return f"internal error ({type(exc).__name__}: {msg})"


def public_error_reply(exc: Exception) -> str:
    """The whole reply :func:`tool_handler` gives for ``exc``, prefix included."""
    text = public_error_text(exc)
    if isinstance(exc, RetryableError):
        return f"Error (retryable): {text}"
    if isinstance(exc, PermanentError):
        return f"Error (permanent): {text}"
    return f"Error: {text}"


def tool_handler(fn):
    """Wrap an async tool function with standardised error handling.

    Catches any ``Exception``, logs it, and returns ``"Error: …"`` so the
    MCP client always receives a well-formed string response.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs) -> str:
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            logger.error("%s failed: %s", fn.__name__, exc, exc_info=True)
            return public_error_reply(exc)

    return wrapper
