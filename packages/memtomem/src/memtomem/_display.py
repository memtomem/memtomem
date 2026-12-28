"""Single-line fields for human-readable CLI and MCP output."""

from __future__ import annotations


def chunk_preview(content: str, limit: int, *, quote: bool = False) -> str:
    """Count original characters and keep the usual space for LF.

    Quote previews alongside chunk IDs so the body cannot close its own
    field. In terminal tables and prose, keep printable text as written.
    """
    text = content[:limit].replace("\n", " ")
    return quoted(text) if quote else escaped(text)


def quoted(text: str) -> str:
    """*text* in double quotes, on one line.

    Headings, tags, namespaces, paths and bodies are whatever a file or a
    caller stored. Quoted, with the quote, the backslash and every
    non-printable character escaped, such a value cannot end its own field,
    pass for the next one, or start a line that reads as evidence.
    ``str.isprintable`` is false for the line breaks ``splitlines`` honours
    beyond ``\\n`` (U+0085, U+2028) as well as for control characters.
    """
    return f'"{escaped(text, chr(34) + chr(92))}"'


def escaped(text: str, specials: str = "") -> str:
    """*text* with every non-printable character, and each of *specials*, escaped."""
    return "".join(
        "\\" + ch
        if ch in specials
        else ch
        if ch.isprintable()
        else ch.encode("unicode_escape").decode("ascii")
        for ch in text
    )
