"""Personal OAuth for Notion's hosted MCP server, with a loopback PKCE callback."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import time
import webbrowser
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from memtomem.collections import credentials
from memtomem.collections.common import (
    CollectionError,
    check_status,
    invalid_response,
    is_bearer_token,
)

ISSUER = "https://mcp.notion.com"
RESOURCE = ISSUER + "/mcp"


def _token_record(data: dict, client_id: str, previous_refresh: str | None = None) -> dict:
    access = data.get("access_token")
    if not is_bearer_token(access) or str(data.get("token_type", "")).lower() != "bearer":
        raise invalid_response()
    lifetime = data.get("expires_in")
    if lifetime is not None and (type(lifetime) is not int or lifetime <= 0):
        raise invalid_response()
    refresh = data.get("refresh_token")
    if refresh is None:
        refresh = previous_refresh
    elif not isinstance(refresh, str) or not refresh:
        raise invalid_response()
    return {
        "client_id": client_id,
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": time.time() + lifetime if lifetime is not None else None,
    }


async def authorize() -> dict:
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    callback: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def receive(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        message = b"400 Bad Request"
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
            method, target, _ = request.split(b"\r\n", 1)[0].decode("ascii").split(" ")
            path = urlsplit(target)
            # Keep blank values so "iss=" or a second blank "code=" is not read as absent.
            args = parse_qs(path.query, keep_blank_values=True)
            if (
                method == "GET"
                and path.path == "/callback"
                and args.get("state") == [state]
                and args.get("iss", [ISSUER]) == [ISSUER]
                and not callback.done()
            ):
                if "error" in args:
                    # A blank or repeated error is malformed: refuse it, keep waiting.
                    if len(args["error"]) == 1 and args["error"][0]:
                        callback.set_exception(
                            CollectionError(
                                "permission_denied", "Notion authorization was declined."
                            )
                        )
                elif len(args.get("code", [])) == 1 and args["code"][0]:
                    callback.set_result(args["code"][0])
                    message = b"200 OK"
            writer.write(
                b"HTTP/1.1 "
                + message
                + b"\r\nConnection: close\r\nCache-Control: no-store\r\n\r\nReturn to your terminal."
            )
            await writer.drain()
        except (
            OSError,
            ValueError,
            TimeoutError,
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
        ):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(receive, "127.0.0.1", 0, limit=8192)
    async with server, httpx.AsyncClient(timeout=15, trust_env=False) as client:
        redirect = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/callback"
        registration = await client.post(
            ISSUER + "/register",
            json={
                "client_name": "memtomem local collections",
                "redirect_uris": [redirect],
                # A public OAuth client (PKCE, no client secret); "none" is the method name.
                "token_endpoint_auth_method": "none",  # nosec B105
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        check_status(registration.status_code, registration.headers.get("retry-after"))
        app = registration.json()
        client_id = app.get("client_id")
        if (
            not isinstance(client_id, str)
            or not client_id
            or app.get("token_endpoint_auth_method", "none") != "none"
        ):
            raise invalid_response()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect,
            "scope": "default",
            "resource": RESOURCE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if not await asyncio.to_thread(webbrowser.open, ISSUER + "/authorize?" + urlencode(params)):
            raise CollectionError(
                "browser_unavailable", "Open the connection from a terminal with a browser."
            )
        code = await asyncio.wait_for(callback, timeout=180)
        response = await client.post(
            ISSUER + "/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "code_verifier": verifier,
                "redirect_uri": redirect,
                "resource": RESOURCE,
            },
        )
        check_status(response.status_code, response.headers.get("retry-after"))
        return _token_record(response.json(), client_id)


def usable_record(record: dict) -> dict:
    """Return the stored connection to search with, refreshed if its token has expired.

    Refresh runs under the same cross-process lock as connect and disconnect, so the
    result can be a newer connection than *record*; callers act on the one returned.
    """

    def expired(row: dict) -> bool:
        expiry = row.get("expires_at")
        return expiry is not None and expiry <= time.time() + 30

    if not expired(record):
        return record
    with credentials.change_lock("notion"):
        current = credentials.load_held("notion")
        if current is None:
            raise CollectionError(
                "not_connected", "Connect Notion with mm collection connect notion."
            )
        # Blocked by another process since the caller read it; a refresh must not unblock it.
        if current.get("blocked"):
            raise credentials.blocked_error()
        # A connection an earlier search left unconfirmed is not refreshed either: the
        # token request would spend its refresh token for a search that will be refused.
        credentials.check_unconfirmed("notion", current)
        if not expired(current):
            return current
        if not current.get("refresh_token"):
            check_status(401)
        # The reply may rotate the refresh token, and the one stored is spent by the request:
        # a cleanup that fails inside the save would leave the new one unstored.
        credentials.clear_legacy("notion")
        with httpx.Client(timeout=10, trust_env=False) as client:
            response = client.post(
                ISSUER + "/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": current["client_id"],
                    "refresh_token": current["refresh_token"],
                    "resource": RESOURCE,
                },
            )
        if response.status_code == 400 and response.json().get("error") == "invalid_grant":
            check_status(401)
        check_status(response.status_code, response.headers.get("retry-after"))
        updated = _token_record(response.json(), current["client_id"], current["refresh_token"])
        credentials.save("notion", updated)
        return updated
