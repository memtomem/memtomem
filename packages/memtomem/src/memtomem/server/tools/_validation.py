"""Shared argument validators for MCP tool surfaces.

Helpers here exist because a tool argument reaches the body through two
different doors: the direct FastMCP call (which builds a *lax* pydantic
model from the annotations and will happily coerce ``1`` / ``"true"``)
and the ``mem_do`` dispatcher (which forwards the caller's ``params``
dict unvalidated). Anything gating a destructive or consent-shaped
action has to hold on both.
"""

from __future__ import annotations

#: The longest repr an error message quotes back to the caller.
_MAX_QUOTED_VALUE = 64

#: The exact types ``describe_value`` measures or quotes: what JSON decodes to.
_DESCRIBED_TYPES = (str, int, float, bool, type(None), list, tuple, dict)


def describe_value(value: object) -> str:
    """*value* for an error message: its type, and its repr only while that
    fits ``_MAX_QUOTED_VALUE``.

    The common mistakes read in full (``str 'false'``, ``int 1``,
    ``NoneType None``). A container is never quoted, only counted: the repr of
    even a one-item list renders everything nested in it, and can raise (an
    int over the int-string limit, deep nesting). A long string or int is
    measured without computing its repr.

    Only a value whose type is exactly one of ``_DESCRIBED_TYPES`` is measured
    or quoted. A subclass, which only a direct Python caller can pass, may
    format or measure itself any way it likes, so it is named by its type
    alone and none of its methods runs.
    """
    kind = type(value).__name__
    if type(value) not in _DESCRIBED_TYPES:
        return kind
    if isinstance(value, (list, tuple, dict)):
        n = len(value)
        return f"{kind} of {n} item{'' if n == 1 else 's'}"
    if isinstance(value, str):
        if len(value) <= _MAX_QUOTED_VALUE:
            shown = repr(value)
            if len(shown) <= _MAX_QUOTED_VALUE:
                return f"{kind} {shown}"
        return f"{kind} of {len(value)} characters"
    if isinstance(value, int):
        # 256 bits is over 64 decimal digits, so nothing quotable is skipped,
        # and an int past the int-string limit would make ``repr`` raise.
        if value.bit_length() <= 256:
            shown = repr(value)
            if len(shown) <= _MAX_QUOTED_VALUE:
                return f"{kind} {shown}"
        return f"{kind} too long to quote"
    return f"{kind} {value!r}"  # None or a float: a short repr by construction


def strict_bool(value: object, field: str) -> bool:
    """Accept ONLY a literal ``True`` / ``False``; reject anything else.

    The MCP twin of the web ``_only_literal_true`` validator, generalized to
    both polarities because a *falsy-looking* string is the dangerous direction
    here: ``"false"`` is truthy in Python, so a coercing implementation would
    turn a declined consent into a write. Fails closed with a crisp message
    instead of silently normalizing, so a malformed agent call is corrected
    rather than acted on. ``1`` / ``0`` are rejected too (``1 is True`` is
    ``False`` — ints are not booleans).
    """
    if value is True or value is False:
        return value
    raise ValueError(
        f"{field} must be a literal boolean (true/false), got "
        f"{describe_value(value)} — a stringified boolean is refused "
        "because 'false' would read as true."
    )
