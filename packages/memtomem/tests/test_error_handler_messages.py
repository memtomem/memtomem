"""The exact replies ``tool_handler`` gives, which the importers' per-file report reuses (#3185)."""

from __future__ import annotations

import pytest

from memtomem.errors import Mem2MemError, PermanentError, RetryableError, StorageError
from memtomem.server.error_handler import public_error_text, tool_handler

_CASES = [
    (RetryableError("try later"), "Error (retryable): try later", "try later"),
    (PermanentError("never"), "Error (permanent): never", "never"),
    (ValueError("bad value"), "Error: bad value", "bad value"),
    (TimeoutError("lock wait"), "Error: lock wait", "lock wait"),
    (
        StorageError("/private/path", public_message="store unavailable"),
        "Error: store unavailable",
        "store unavailable",
    ),
    # A bare ``Mem2MemError`` is not a known type: its public text still goes
    # inside the internal-error wrapper.
    (
        Mem2MemError("/private/path", public_message="vetted"),
        "Error: internal error (Mem2MemError: vetted)",
        "internal error (Mem2MemError: vetted)",
    ),
    (
        RuntimeError("boom"),
        "Error: internal error (RuntimeError: boom)",
        "internal error (RuntimeError: boom)",
    ),
]


@pytest.mark.parametrize(
    ("exc", "reply", "text"), _CASES, ids=[type(c[0]).__name__ for c in _CASES]
)
async def test_tool_handler_reply_and_the_shared_text(exc, reply, text):
    @tool_handler
    async def tool() -> str:
        raise exc

    assert await tool() == reply
    assert public_error_text(exc) == text
