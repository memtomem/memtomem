"""Compression and Cache-Control on the Web UI's static mount.

Pins ``memtomem.web.static_serving``: versioned assets whose ``?v=`` names the
bytes on disk are cached as immutable, everything else revalidates, static
responses are gzip-compressed, and ``/api`` responses are left alone.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.web.app import create_app
from memtomem.web.static_cache_manifest import INDEX_PATH, file_sha256
from memtomem.web.static_serving import (
    IMMUTABLE_CACHE_CONTROL,
    REVALIDATE_CACHE_CONTROL,
    current_asset_versions,
)


def _index_version(path: str) -> str:
    html = INDEX_PATH.read_text(encoding="utf-8")
    match = re.search(rf'"{re.escape(path)}\?v=(\d+)"', html)
    assert match, f"{path} not referenced with ?v= in index.html"
    return match.group(1)


async def _get(path: str, *, mode: str = "prod", **headers: str):
    app = create_app(mode=mode)  # type: ignore[arg-type]
    transport = ASGITransport(app=app, client=("127.0.0.1", 0))
    async with AsyncClient(transport=transport, base_url="http://testserver") as c:
        return await c.get(path, headers=headers)


@pytest.mark.asyncio
async def test_current_versioned_asset_is_immutable_and_gzipped() -> None:
    version = _index_version("/app.js")
    resp = await _get(f"/app.js?v={version}", **{"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    assert resp.headers["content-encoding"] == "gzip"
    # Security headers still apply on the static mount.
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_stale_or_missing_version_revalidates() -> None:
    stale = await _get("/app.js?v=1")
    bare = await _get("/app.js")
    assert stale.headers["cache-control"] == REVALIDATE_CACHE_CONTROL
    assert bare.headers["cache-control"] == REVALIDATE_CACHE_CONTROL


@pytest.mark.asyncio
async def test_index_html_revalidates() -> None:
    resp = await _get("/")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == REVALIDATE_CACHE_CONTROL
    assert "etag" in resp.headers


@pytest.mark.asyncio
async def test_dev_mode_never_immutable() -> None:
    version = _index_version("/app.js")
    resp = await _get(f"/app.js?v={version}", mode="dev")
    assert resp.headers["cache-control"] == REVALIDATE_CACHE_CONTROL


@pytest.mark.asyncio
async def test_no_gzip_without_accept_encoding() -> None:
    resp = await _get("/app.js", **{"Accept-Encoding": "identity"})
    assert "content-encoding" not in resp.headers


@pytest.mark.asyncio
async def test_api_responses_untouched() -> None:
    resp = await _get("/api/does-not-exist", **{"Accept-Encoding": "gzip"})
    assert resp.status_code == 404
    assert "content-encoding" not in resp.headers
    assert resp.headers.get("cache-control") != IMMUTABLE_CACHE_CONTROL


def test_every_index_asset_is_immutable_eligible() -> None:
    """Each ``?v=`` URL in index.html maps to its current on-disk bytes."""
    versions = current_asset_versions()
    html = INDEX_PATH.read_text(encoding="utf-8")
    refs = re.findall(r'"(/[^"?]+\.(?:js|css))\?v=(\d+)"', html)
    assert refs
    for path, version in refs:
        assert versions.get(path) == version, path


def test_edited_asset_without_version_bump_is_not_immutable(tmp_path: Path) -> None:
    static = tmp_path / "static"
    static.mkdir()
    asset = static / "a.js"
    asset.write_text("one", encoding="utf-8")
    manifest = tmp_path / "cache-versions.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assets": {"/a.js": {"versions": {"1": file_sha256(asset)}}},
                "excluded": {},
            }
        ),
        encoding="utf-8",
    )
    assert current_asset_versions(manifest, static) == {"/a.js": "1"}

    asset.write_text("two", encoding="utf-8")
    assert current_asset_versions(manifest, static) == {}


def test_unreadable_manifest_falls_back_to_revalidate(tmp_path: Path) -> None:
    assert current_asset_versions(tmp_path / "missing.json", tmp_path) == {}
