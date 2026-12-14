"""Compression and HTTP caching for the Web UI's static mount.

The SPA loads ~35 JS/CSS files on every page view. Without this wrapper each
one is sent uncompressed (~2 MB in total) and, because Starlette's
``StaticFiles`` only emits ``ETag`` / ``Last-Modified``, a warm reload still
costs one conditional request per file.

:func:`wrap_static_app` fixes both, for the static mount only (``/api`` never
passes through it, so JSON and SSE responses are untouched):

* **Compression** — Starlette's ``GZipMiddleware`` for responses of at least
  1 KiB, when ``Accept-Encoding`` allows ``gzip`` (``q=0`` refuses it) and
  the request has no ``Range``. ``ETag`` becomes weak because the gzip and
  identity bodies share it.
* **Caching** — a ``?v=N`` URL is ``immutable`` for a year *only* when ``N``
  is a version ``cache-versions.json`` records for the exact bytes on disk
  right now. The digest is re-checked whenever the file's mtime or size
  changes, so a local edit that has not bumped its ``?v=`` (or a stale query
  from an old tab) falls back to ``no-cache`` instead of pinning the wrong
  bytes for a year. Everything else
  — ``index.html``, unversioned files, locales — is ``no-cache``: the browser
  keeps a copy but revalidates it through the existing ``ETag``.

In ``dev`` mode every static response is ``no-cache`` so a maintainer editing
assets in place never fights the browser cache.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import parse_qsl

from starlette.datastructures import Headers, MutableHeaders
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

# ``private``: the assets are not secret, but a deployment fronted by an
# authenticating proxy should not have them kept by shared caches either.
IMMUTABLE_CACHE_CONTROL = "private, max-age=31536000, immutable"
REVALIDATE_CACHE_CONTROL = "no-cache"
GZIP_MINIMUM_SIZE = 1024


def load_recorded_versions(manifest_path: Path = MANIFEST_PATH) -> dict[str, dict[str, str]]:
    """Return ``{url_path: {version: sha256}}`` from the manifest.

    A missing, unreadable or invalid manifest yields ``{}`` (every response
    revalidates) rather than failing app startup.
    """
    try:
        return load_manifest(manifest_path).assets
    except (StaticCacheManifestError, UnicodeDecodeError, ValueError) as exc:
        logger.warning("Static cache manifest unavailable; serving assets as no-cache: %s", exc)
        return {}


class AssetVersionIndex:
    """Which ``?v=`` values name the bytes currently on disk, per asset.

    Digests are cached by ``(mtime_ns, size)`` and recomputed when the file
    changes, so an asset edited while ``mm web`` runs stops being immutable
    at once instead of pinning new bytes under an old URL for a year. Every
    recorded version whose digest matches counts: an asset reverted to
    earlier bytes is appended to the manifest under a new version that
    shares the old version's digest, and both URLs name the same bytes.
    """

    def __init__(
        self, recorded: Mapping[str, Mapping[str, str]], static_dir: Path = STATIC_DIR
    ) -> None:
        self._recorded = {path: dict(versions) for path, versions in recorded.items()}
        self._static_dir = static_dir
        self._cache: dict[str, tuple[tuple[int, int], frozenset[str]]] = {}

    def current_versions(self, url_path: str) -> frozenset[str]:
        versions = self._recorded.get(url_path)
        if not versions:
            return frozenset()
        file_path = self._static_dir / url_path.lstrip("/")
        try:
            st = os.stat(file_path)
        except OSError:
            self._cache.pop(url_path, None)
            return frozenset()
        key = (st.st_mtime_ns, st.st_size)
        cached = self._cache.get(url_path)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            digest = file_sha256(file_path)
        except OSError:
            return frozenset()
        matching = frozenset(v for v, recorded in versions.items() if recorded == digest)
        self._cache[url_path] = (key, matching)
        return matching


def current_asset_versions(
    manifest_path: Path = MANIFEST_PATH, static_dir: Path = STATIC_DIR
) -> dict[str, frozenset[str]]:
    """Snapshot of :class:`AssetVersionIndex` for every recorded asset."""
    recorded = load_recorded_versions(manifest_path)
    index = AssetVersionIndex(recorded, static_dir)
    snapshot = {path: index.current_versions(path) for path in recorded}
    return {path: versions for path, versions in snapshot.items() if versions}


def _route_path(scope: Scope) -> str:
    """The request path below the app's ``root_path`` (as ``StaticFiles`` sees it)."""
    path: str = scope.get("path", "")
    root_path: str = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        rest = path[len(root_path) :]
        if rest == "" or rest.startswith("/"):
            return rest or "/"
    return path


def _requested_version(scope: Scope) -> str | None:
    """``N`` when the query string is exactly ``v=N``; anything else is unversioned."""
    query = scope.get("query_string", b"").decode("latin-1")
    pairs = parse_qsl(query, keep_blank_values=True)
    if len(pairs) == 1 and pairs[0][0] == "v":
        return pairs[0][1]
    return None


class StaticCacheControlMiddleware:
    """Set ``Cache-Control``, ``Vary`` and a weak ``ETag`` on static responses."""

    def __init__(self, app: ASGIApp, *, versions: AssetVersionIndex | None) -> None:
        self.app = app
        self.versions = versions

    def _cache_control(self, scope: Scope) -> str:
        if self.versions is None:
            return REVALIDATE_CACHE_CONTROL
        requested = _requested_version(scope)
        if requested is None:
            return REVALIDATE_CACHE_CONTROL
        if requested in self.versions.current_versions(_route_path(scope)):
            return IMMUTABLE_CACHE_CONTROL
        return REVALIDATE_CACHE_CONTROL

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cache_control = self._cache_control(scope)

        async def send_with_cache_headers(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] in (200, 206, 304):
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = cache_control
                headers.add_vary_header("Accept-Encoding")
                # The gzip and identity bodies share one ETag, so it must be
                # weak: a strong one would let ``If-Range`` splice a byte range
                # of the raw file onto a cached compressed body. If-None-Match
                # still matches (StaticFiles strips ``W/`` when comparing).
                etag = headers.get("etag")
                if etag and not etag.startswith("W/"):
                    headers["etag"] = f"W/{etag}"
            await send(message)

        await self.app(scope, receive, send_with_cache_headers)


def _accepts_gzip(accept_encoding: str) -> bool:
    """RFC 9110 negotiation: ``gzip`` (or ``*``) with ``q`` above zero."""
    weights: dict[str, float] = {}
    for item in accept_encoding.split(","):
        coding, *params = (part.strip() for part in item.split(";"))
        if not coding:
            continue
        q = 1.0
        for param in params:
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    q = float(value)
                except ValueError:
                    q = 0.0
        weights[coding.lower()] = q
    if "gzip" in weights:
        return weights["gzip"] > 0
    return weights.get("*", 0.0) > 0


class StaticGZipMiddleware:
    """Gzip only when the client accepts it and asked for the whole body."""

    def __init__(self, app: ASGIApp, *, minimum_size: int = GZIP_MINIMUM_SIZE) -> None:
        self.identity = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if "range" not in headers and _accepts_gzip(headers.get("accept-encoding", "")):
                await self.gzip(scope, receive, send)
                return
        await self.identity(scope, receive, send)


def wrap_static_app(static_app: ASGIApp, *, mode: str) -> ASGIApp:
    """Wrap the ``StaticFiles`` mount with caching and compression."""

    versions = AssetVersionIndex(load_recorded_versions()) if mode == "prod" else None
    cached = StaticCacheControlMiddleware(static_app, versions=versions)
    return StaticGZipMiddleware(cached)
