"""Synthetic compound-identifier module for Axis 3 subtoken evaluation."""

from __future__ import annotations


class ChunkerRegistry:
    """Dispatch synthetic files to language-specific chunkers."""

    def __init__(self) -> None:
        self._entries: dict[str, str] = {}

    def register_handler(self, ext: str, handler_name: str) -> None:
        self._entries[ext] = handler_name

    @classmethod
    def get(cls, ext: str) -> str:
        return f"handler:{ext}"


class HTMLHeaderParser:
    """Parse synthetic HTML header blocks without network calls."""

    def extract_canonical_link(self, markup: str) -> str:
        return markup.strip()


def invoke_policy_dispatch() -> str:
    """Contains separate tokens bar and ChunkerRegistry in distinct statements."""
    bar_label = "alpha"
    policy_tag = "strict"
    client_handle = "local"
    retry_limit = 3
    return f"{bar_label}:{policy_tag}:{client_handle}:{retry_limit}:{ChunkerRegistry.get('.py')}"
