"""What a surface that shows the configuration may print: CLI, MCP and Web."""

from __future__ import annotations

import re
from typing import Any

MASK = "***"

# Settings that hold a URL, and whether a usual API path in it may be shown. A
# webhook's path is often the credential itself.
_URL_SETTINGS = {
    "embedding.base_url": True,
    "llm.base_url": True,
    "session_trace.langfuse_host": True,
    "webhook.url": False,
    "webhook.proxy": False,
}
# The whole text has to have this shape. A URL parser is no help here: it accepts
# ``https://host\\token`` and calls ``host\\token`` the host.
_URL = re.compile(
    r"(?P<scheme>(?:https?|socks[45][ah]?)://)"
    r"(?P<user>[^/?#\\\s]*@)?"
    r"(?P<host>\w[\w.-]*|\[[0-9a-f:.]+\])(?P<port>:[0-9]{1,5})?"
    r"(?P<path>/[^?#]*)?(?P<rest>[?#].*)?",
    re.IGNORECASE | re.DOTALL,
)
# ``localhost:11434`` without ``http://`` is a common mistake, and worth showing.
# Any other ``name:1234`` may be a user and a password.
_LOCAL_HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?/?", re.IGNORECASE)
_API_PATH = re.compile(r"(?:/(?:api|openai|v[0-9](?:beta)?))*/?")
# Not a secret by itself, but half of a key pair, and shown nowhere it is needed.
_ALSO_MASKED = "session_trace.langfuse_public_key"


def is_secret_key(key: str) -> bool:
    """Return whether a configuration field name carries secret material."""
    normalized = key.casefold()
    return normalized in {"api_key", "secret"} or normalized.endswith("_secret_key")


def _shown_url(url: str, *, api_path: bool) -> str:
    """*url* with its user info, query and path masked, or ``***`` as a whole.

    The path stays when it is a usual API path and *api_path* is set. The whole is
    masked unless every part is where it belongs, since a credential could
    otherwise be in any of them.
    """
    parts = _URL.fullmatch(url)
    if parts is None:
        return url if api_path and _LOCAL_HOST.fullmatch(url) else MASK
    path, rest = parts["path"] or "", parts["rest"] or ""
    if "@" in path + rest:
        # An unencoded ``/``, ``?`` or ``#`` in the password ends the host part early.
        return MASK
    if path != "/" and not (api_path and _API_PATH.fullmatch(path)):
        path = path and f"/{MASK}"
    user = f"{MASK}@" if parts["user"] else ""
    port = parts["port"] or ""
    return f"{parts['scheme']}{user}{parts['host']}{port}{path}{f'?{MASK}' if rest else ''}"


def _is_under(setting: str, parent: str) -> bool:
    """Whatever the case: ``mm init`` also lists a misspelled ``webhook.URL``."""
    return f"{setting.lower()}.".startswith(f"{parent}.")


def _url_setting(setting: str) -> str | None:
    """The URL setting that *setting* is, or lies under."""
    return next((u for u in _URL_SETTINGS if _is_under(setting, u)), None)


def shown_name(setting: str) -> str:
    """The dotted name *setting*, cut after a URL setting.

    A name below one comes from a value of the wrong type, and can be the URL itself:
    ``{"webhook": {"url": {"https://host/token": true}}}``.
    """
    url = _url_setting(setting)
    return setting[: len(url)] if url else setting


def refuse_masked(value: object) -> None:
    """Raise if *value* is what a surface shows in place of a credential."""
    if isinstance(value, str) and MASK in value:
        raise ValueError(
            f"the value contains {MASK}, which stands for a hidden part; give it in full"
        )


def mask_secrets(value: Any, setting: str = "") -> Any:
    """*value* without the credentials in it, in the same shape.

    *setting* is the dotted name *value* belongs to (``webhook.url``), and empty for a
    whole configuration. A value under a secret name is masked, and a URL setting
    shows what identifies the endpoint.
    """
    if value in (None, ""):
        return value
    if any(is_secret_key(part) for part in setting.split(".")) or _is_under(setting, _ALSO_MASKED):
        return MASK
    url = _url_setting(setting)
    if url is not None:
        shown = isinstance(value, str) and url == setting.lower()
        return _shown_url(value, api_path=_URL_SETTINGS[url]) if shown else MASK
    if isinstance(value, dict):
        prefix = f"{setting}." if setting else ""
        return {key: mask_secrets(child, f"{prefix}{key}") for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(mask_secrets(item, setting) for item in value)
    return value
