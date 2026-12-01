"""Slack Real-time Search. Only user-initiated public-channel message searches."""

import re

import httpx

from memtomem.collections.common import (
    CollectionError,
    Hit,
    check_status,
    invalid_response,
    is_bearer_token,
)


# Slack scope names are lowercase words joined by ":" and "." (search:read.public); no
# hyphen or digit, so a token such as xoxp-... can never pass as one.
_SCOPE = re.compile(r"[a-z]+(?:[:.][a-z_]+){0,4}")


def _missing_scope(granted: object) -> CollectionError:
    # Scope names are not secrets and are what the user must fix; echo only names
    # shaped like Slack scopes, never other text from the response.
    names = [s.strip() for s in granted.split(",")] if isinstance(granted, str) else []
    names = [s for s in names if _SCOPE.fullmatch(s)][:30]
    has = f" (granted: {', '.join(names)})" if names else ""
    return CollectionError(
        "permission_denied",
        f"This Slack token lacks the search:read.public user scope{has}. Add it to your "
        "Slack app's user token scopes, reinstall the app, and connect again.",
    )


async def _call(method: str, token: str, params: dict) -> tuple[dict, httpx.Headers]:
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        response = await client.post(
            f"https://slack.com/api/{method}",
            headers={
                "Authorization": f"Bearer {token}",
                "Cache-Control": "no-store",
                # Without a charset Slack attaches a missing_charset warning to every reply.
                "Content-Type": "application/json; charset=utf-8",
            },
            json=params,
        )
    check_status(response.status_code, response.headers.get("retry-after"))
    data = response.json()
    if not isinstance(data, dict):
        raise invalid_response()
    if data.get("ok") is not True:
        code = data.get("error")
        if code == "missing_scope":
            raise _missing_scope(data.get("provided"))
        if code in (
            "invalid_auth",
            "token_expired",
            "token_revoked",
            "account_inactive",
            "not_authed",
        ):
            check_status(401)
        if code in (
            "access_denied",
            "ekm_access_denied",
            "feature_not_enabled",
            "enterprise_is_restricted",
            "no_permission",
            "not_allowed_token_type",
            "restricted_action",
            "not_allowed",
            "team_access_not_granted",
        ):
            check_status(403)
        if code == "ratelimited":
            check_status(429, response.headers.get("retry-after"))
        raise CollectionError("provider_error", "Slack could not complete the request.")
    return data, response.headers


async def verify(token: str) -> None:
    if not is_bearer_token(token) or not token.startswith(("xoxp-", "xoxe.xoxp-")):
        raise CollectionError(
            "invalid_token", "Supply a Slack OAuth user token issued to your app."
        )
    _, headers = await _call("auth.test", token, {})
    granted = headers.get("x-oauth-scopes", "")
    if "search:read.public" not in [s.strip() for s in granted.split(",")]:
        raise _missing_scope(granted)


async def search(token: str, query: str) -> list[Hit]:
    data, _ = await _call(
        "assistant.search.context",
        token,
        {
            "query": query,
            "content_types": ["messages"],
            "channel_types": ["public_channel"],
            "limit": 10,
        },
    )
    # Slack documents no zero-match example and may omit either key on a successful
    # reply; absence is an empty result, a value of the wrong type is not.
    results = data.get("results")
    if results is None:
        results = {}
    if not isinstance(results, dict):
        raise invalid_response()
    messages = results.get("messages")
    if messages is None:
        messages = []
    if not isinstance(messages, list):
        raise invalid_response()
    hits = []
    for item in messages[:10]:
        if not isinstance(item, dict):
            raise invalid_response()
        hits.append(
            Hit.from_item(
                "slack",
                item.get("channel_name") or item.get("channel_id"),
                item.get("permalink"),
                item.get("content"),
            )
        )
    return hits
