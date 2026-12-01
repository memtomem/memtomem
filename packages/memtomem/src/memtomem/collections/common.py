"""Provider-independent output and public errors. Never include remote error bodies."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

NAMES = ("notion", "slack")


def is_bearer_token(value: object) -> bool:
    """Visible ASCII only: HTTP clients echo a rejected header value into exceptions and logs."""
    return isinstance(value, str) and bool(value) and all("!" <= c <= "~" for c in value)


class CollectionError(Exception):
    def __init__(self, code: str, message: str, retry_after: str | None = None):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after

    def payload(self) -> dict:
        result = {"error": str(self), "code": self.code}
        if self.retry_after is not None:
            result["retry_after"] = self.retry_after
        return result


def check_status(status: int, retry_after: str | None = None) -> None:
    if status == 429:
        # Providers give a number of seconds. Do not echo arbitrary response headers.
        seconds = (
            retry_after if retry_after and retry_after.isascii() and retry_after.isdigit() else None
        )
        raise CollectionError("rate_limited", "Provider rate limit reached.", seconds)
    if status == 401:
        raise CollectionError(
            "reauth_required", "Reconnect this collection with mm collection connect."
        )
    if status == 403:
        raise CollectionError(
            "permission_denied", "This account lacks access to the search service."
        )
    if not 200 <= status < 300:
        raise CollectionError("provider_error", "The provider could not complete the request.")


def invalid_response() -> CollectionError:
    return CollectionError(
        "invalid_response", "The provider returned an unrecognized search response."
    )


@dataclass(frozen=True)
class Hit:
    collection: str
    title: str
    url: str
    excerpt: str

    @classmethod
    def from_item(cls, collection: str, title: object, url: object, excerpt: object) -> Hit:
        if not isinstance(url, str) or any(not c.isprintable() or c.isspace() for c in url):
            raise invalid_response()
        try:
            parts = urlsplit(url)
            valid = (
                parts.scheme == "https"
                and parts.hostname
                and not parts.username
                and not parts.password
            )
        except ValueError:
            valid = False
        if not valid or not isinstance(title, str) or not title.strip():
            raise invalid_response()
        if excerpt is None:
            excerpt = ""
        if not isinstance(excerpt, str):
            raise invalid_response()

        def plain(s: str, limit: int) -> str:
            return "".join(c if c.isprintable() else " " for c in s[:limit])

        return cls(collection, plain(title, 240), url, plain(excerpt, 500))


def search_payload(collection: str, hits: list[Hit]) -> dict:
    return {"collection": collection, "results": [asdict(hit) for hit in hits]}


def encode(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)
