"""Regression tests for POST /api/upload optional namespace query parameter."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem import privacy
from memtomem.config import Mem2MemConfig, StorageConfig
from memtomem.embedding.noop import NoopEmbedder
from memtomem.indexing.engine import IndexEngine
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.web.app import create_app
from .helpers import set_home


async def _make_upload_app(tmp_path: Path):
    cfg_dir = tmp_path / ".memtomem"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text("{}", encoding="utf-8")
    db_path = tmp_path / "upload-ns.db"
    sc = StorageConfig(sqlite_path=db_path)
    storage = SqliteBackend(sc)
    await storage.initialize()
    cfg = Mem2MemConfig(storage=sc)
    engine = IndexEngine(storage=storage, embedder=NoopEmbedder(), config=cfg.indexing)
    app = create_app()
    app.state.config = cfg
    app.state.storage = storage
    app.state.index_engine = engine
    app.state.search_pipeline = SimpleNamespace(invalidate_cache=lambda: None)
    return app, storage


class TestUploadNamespace:
    @pytest.fixture(autouse=True)
    def _reset_privacy(self):
        privacy.reset_for_tests()
        yield
        privacy.reset_for_tests()

    @pytest.mark.parametrize(
        "bad_ns",
        [
            "   ",
            "a,b",
            "foo*",
            "!system",
            "agent-runtime:foo:bar",
        ],
    )
    async def test_upload_rejects_invalid_or_reserved_namespace_with_400(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        bad_ns: str,
    ) -> None:
        set_home(monkeypatch, tmp_path)
        app, storage = await _make_upload_app(tmp_path)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/upload",
                    params={"namespace": bad_ns},
                    files=[("files", ("note.md", b"# Hello\n\nSome content.\n", "text/markdown"))],
                )
            assert resp.status_code == 400, resp.text
            assert not (tmp_path / ".memtomem" / "uploads" / "note.md").exists()
        finally:
            await storage.close()

    @pytest.mark.parametrize(
        ("query_ns", "expected_ns"),
        [
            ("project-alpha", "project-alpha"),
            ("", "default"),
        ],
    )
    async def test_upload_persists_valid_namespace_on_indexed_chunks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        query_ns: str,
        expected_ns: str,
    ) -> None:
        set_home(monkeypatch, tmp_path)
        app, storage = await _make_upload_app(tmp_path)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/upload",
                    params={"namespace": query_ns},
                    files=[
                        (
                            "files",
                            (
                                "alpha.md",
                                b"# Architecture\n\nAlpha namespace upload verification.\n",
                                "text/markdown",
                            ),
                        )
                    ],
                )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["files"][0].get("error") in (None, "")
            assert body["files"][0]["indexed_chunks"] >= 1

            recalled = await storage.recall_chunks(limit=10)
            assert len(recalled) >= 1
            assert all(c.metadata.namespace == expected_ns for c in recalled)
        finally:
            await storage.close()
