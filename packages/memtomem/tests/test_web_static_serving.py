"""Compression and Cache-Control on the Web UI's static mount.

Pins ``memtomem.web.static_serving``: versioned assets whose ``?v=`` names the
bytes on disk are cached as immutable, everything else revalidates, static
responses are gzip-compressed only when the client accepts it, the shared
ETag is weak, and ``/api`` responses are left alone.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.web.app import create_app
from memtomem.web.static_cache_manifest import INDEX_PATH, file_sha256
from memtomem.web.static_serving import (
    IMMUTABLE_CACHE_CONTROL,
    REVALIDATE_CACHE_CONTROL,
    AssetVersionIndex,
    _accepts_gzip,
    current_asset_versions,
    load_recorded_versions,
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


def _write_manifest(tmp_path: Path, assets: dict[str, dict[str, str]]) -> Path:
    manifest = tmp_path / "cache-versions.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assets": {p: {"versions": v} for p, v in assets.items()},
                "excluded": {},
            }
        ),
        encoding="utf-8",
    )
    return manifest


# ── HTTP behaviour through the real app ──────────────────────────────────


@pytest.mark.asyncio
async def test_current_versioned_asset_is_immutable_and_gzipped() -> None:
    version = _index_version("/app.js")
    resp = await _get(f"/app.js?v={version}", **{"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL
    assert resp.headers["content-encoding"] == "gzip"
    assert "accept-encoding" in resp.headers["vary"].lower()
    assert resp.headers["etag"].startswith("W/")
    # Security headers still apply on the static mount.
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_stale_missing_or_extra_query_revalidates() -> None:
    version = _index_version("/app.js")
    for url in ("/app.js?v=1", "/app.js", f"/app.js?v={version}&_=1"):
        resp = await _get(url)
        assert resp.headers["cache-control"] == REVALIDATE_CACHE_CONTROL, url


@pytest.mark.asyncio
async def test_index_html_revalidates() -> None:
    resp = await _get("/")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == REVALIDATE_CACHE_CONTROL
    assert "etag" in resp.headers


@pytest.mark.asyncio
async def test_weak_etag_still_answers_304() -> None:
    version = _index_version("/app.js")
    first = await _get(f"/app.js?v={version}")
    etag = first.headers["etag"]
    again = await _get(f"/app.js?v={version}", **{"If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL


@pytest.mark.asyncio
async def test_range_request_is_never_gzipped() -> None:
    resp = await _get("/app.js", **{"Accept-Encoding": "gzip", "Range": "bytes=0-99"})
    assert resp.status_code == 206
    assert "content-encoding" not in resp.headers
    assert len(resp.content) == 100


@pytest.mark.asyncio
async def test_dev_mode_never_immutable() -> None:
    version = _index_version("/app.js")
    resp = await _get(f"/app.js?v={version}", mode="dev")
    assert resp.headers["cache-control"] == REVALIDATE_CACHE_CONTROL


@pytest.mark.asyncio
@pytest.mark.parametrize("accept", ["identity", "gzip;q=0", "br", "*;q=0"])
async def test_no_gzip_unless_accepted(accept: str) -> None:
    resp = await _get("/app.js", **{"Accept-Encoding": accept})
    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers


@pytest.mark.asyncio
async def test_api_responses_untouched() -> None:
    # A large 200 JSON body: it would be compressed if /api went through
    # the static wrapper.
    resp = await _get("/api/openapi.json", **{"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert len(resp.content) > 10_000
    assert "content-encoding" not in resp.headers
    assert resp.headers.get("cache-control") != IMMUTABLE_CACHE_CONTROL


@pytest.mark.asyncio
async def test_swagger_assets_are_immutable_too() -> None:
    docs = await _get("/api/docs")
    match = re.search(r'"(/vendor/swagger/[^"?]+\.js)\?v=(\d+)"', docs.text)
    assert match, "swagger asset reference not found in /api/docs"
    resp = await _get(f"{match.group(1)}?v={match.group(2)}")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == IMMUTABLE_CACHE_CONTROL


# ── Version index ────────────────────────────────────────────────────────


def test_every_index_asset_is_immutable_eligible() -> None:
    """Each ``?v=`` URL in index.html maps to its current on-disk bytes."""
    versions = current_asset_versions()
    html = INDEX_PATH.read_text(encoding="utf-8")
    refs = re.findall(r'"(/[^"?]+\.(?:js|css))\?v=(\d+)"', html)
    assert refs
    for path, version in refs:
        assert version in versions.get(path, frozenset()), path


def test_edit_while_running_stops_immutable(tmp_path: Path) -> None:
    asset = tmp_path / "a.js"
    asset.write_text("one", encoding="utf-8")
    index = AssetVersionIndex({"/a.js": {"1": file_sha256(asset)}}, tmp_path)
    assert index.current_versions("/a.js") == {"1"}

    asset.write_text("two!", encoding="utf-8")
    st = asset.stat()
    os.utime(asset, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert index.current_versions("/a.js") == frozenset()


def test_reverted_asset_matches_every_version_with_its_bytes(tmp_path: Path) -> None:
    asset = tmp_path / "a.js"
    asset.write_text("one", encoding="utf-8")
    one = file_sha256(asset)
    # v1 = "one", v2 = something else, v3 = reverted back to "one".
    index = AssetVersionIndex({"/a.js": {"1": one, "2": "0" * 64, "3": one}}, tmp_path)
    assert index.current_versions("/a.js") == {"1", "3"}


def test_unreadable_manifests_fall_back_to_revalidate(tmp_path: Path) -> None:
    assert load_recorded_versions(tmp_path / "missing.json") == {}
    bad = tmp_path / "latin1.json"
    bad.write_bytes(b'{"schema_version": 1, "assets": {"/\xe9.js": {}}, "excluded": {}}')
    assert load_recorded_versions(bad) == {}


def test_manifest_round_trip(tmp_path: Path) -> None:
    asset = tmp_path / "a.js"
    asset.write_text("x", encoding="utf-8")
    manifest = _write_manifest(tmp_path, {"/a.js": {"1": file_sha256(asset)}})
    assert current_asset_versions(manifest, tmp_path) == {"/a.js": frozenset({"1"})}


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("gzip", True),
        ("gzip, deflate, br", True),
        ("gzip;q=0", False),
        ("gzip;q=0.5", True),
        ("*", True),
        ("*;q=1, gzip;q=0", False),
        ("br;q=1, *;q=0", False),
        ("identity", False),
        ("", False),
    ],
)
def test_accept_encoding_negotiation(header: str, expected: bool) -> None:
    assert _accepts_gzip(header) is expected
