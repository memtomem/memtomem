"""Compression and HTTP caching for the Web UI's static mount.

The SPA loads ~35 JS/CSS files on every page view. Without this wrapper each
one is sent uncompressed (~2 MB in total) and, because Starlette's
``StaticFiles`` only emits ``ETag`` / ``Last-Modified``, a warm reload still
costs one conditional request per file.

:func:`wrap_static_app` fixes both, for the static mount only (``/api`` never
passes through it, so JSON and SSE responses are untouched):

* **Compression** — Starlette's ``GZipMiddleware`` for responses of at least
  1 KiB. ``text/event-stream`` is excluded by Starlette itself.
* **Caching** — a ``?v=N`` URL is ``immutable`` for a year *only* when ``N``
  is the version ``cache-versions.json`` records for the exact bytes on disk
  right now. The digest check runs once at startup, so a local edit that has
  not bumped its ``?v=`` (or a stale query from an old tab) falls back to
  ``no-cache`` instead of pinning the wrong bytes for a year. Everything else
  — ``index.html``, unversioned files, locales — is ``no-cache``: the browser
  keeps a copy but revalidates it through the existing ``ETag``.

In ``dev`` mode every static response is ``no-cache`` so a maintainer editing
assets in place never fights the browser cache.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qs

from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from memtomem.web.static_cache_manifest import (
    MANIFEST_PATH,
    STATIC_DIR,
    StaticCacheManifestError,
    file_sha256,
    load_manifest,
)

logger = logging.getLogger(__name__)

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
REVALIDATE_CACHE_CONTROL = "no-cache"
GZIP_MINIMUM_SIZE = 1024


def current_asset_versions(
    manifest_path: Path = MANIFEST_PATH, static_dir: Path = STATIC_DIR
) -> dict[str, str]:
    """Map each asset URL path to the ``?v=`` version of its on-disk bytes.

    An asset whose current digest matches no recorded version is left out, so
    it is never served as immutable. A missing or invalid manifest yields an
    empty map (every response revalidates) rather than failing startup.
    """
    try:
        manifest = load_manifest(manifest_path)
    except StaticCacheManifestError as exc:
        logger.warning("Static cache manifest unavailable; serving assets as no-cache: %s", exc)
        return {}

    current: dict[str, str] = {}
    for url_path, versions in manifest.assets.items():
        file_path = static_dir / url_path.lstrip("/")
        try:
            digest = file_sha256(file_path)
        except OSError:
            continue
        for version, recorded in versions.items():
            if recorded == digest:
                current[url_path] = version
                break
    return current


class StaticCacheControlMiddleware:
    """Set ``Cache-Control`` on successful static responses (pure ASGI)."""

    def __init__(self, app: ASGIApp, *, immutable_versions: Mapping[str, str]) -> None:
        self.app = app
        self.immutable_versions = dict(immutable_versions)

    def _cache_control(self, scope: Scope) -> str:
        path = scope.get("path", "")
        current = self.immutable_versions.get(path)
        if current is None:
            return REVALIDATE_CACHE_CONTROL
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if query.get("v") == [current]:
            return IMMUTABLE_CACHE_CONTROL
        return REVALIDATE_CACHE_CONTROL

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cache_control = self._cache_control(scope)

        async def send_with_cache_control(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] in (200, 304):
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = cache_control
            await send(message)

        await self.app(scope, receive, send_with_cache_control)


def wrap_static_app(static_app: ASGIApp, *, mode: str) -> ASGIApp:
    """Wrap the ``StaticFiles`` mount with caching and compression."""

    versions = current_asset_versions() if mode == "prod" else {}
    cached = StaticCacheControlMiddleware(static_app, immutable_versions=versions)
    return GZipMiddleware(cached, minimum_size=GZIP_MINIMUM_SIZE)
