"""Namespace mutations must clear the search result TTL cache (#4564).

``SearchPipeline`` caches ranked results for ``search.cache_ttl`` seconds and
keys them on query + filters alone. Without ``invalidate_cache()`` after a
namespace delete, rename, or assign commits, subsequent searches within the
TTL window keep returning stale namespace membership — including chunks
already deleted from the index.
"""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient
import pytest

from helpers import StubCtx, make_chunk
from memtomem.server.context import AppContext
from memtomem.server.tools.meta import mem_do
from memtomem.server.tools.namespace import mem_ns_assign, mem_ns_delete, mem_ns_rename
from memtomem.server.tools.search import mem_search
from memtomem.server.tools.session import mem_session_start
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured


@pytest.fixture
def mcp_env(bm25_only_components, monkeypatch):
    """Real BM25-only ``AppContext`` with ``invalidate_cache`` spied on."""
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    counter = {"calls": 0}
    real_invalidate = comp.search_pipeline.invalidate_cache

    def counting_invalidate() -> None:
        counter["calls"] += 1
        real_invalidate()

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", counting_invalidate)
    return app, comp, mem_dir, counter


def _web_app(comp):
    app = create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    app.state.storage = comp.storage
    app.state.search_pipeline = comp.search_pipeline
    app.state.index_engine = comp.index_engine
    app.state.embedder = comp.embedder
    app.state.config = comp.config
    app.dependency_overrides[require_configured] = lambda: None
    return app


def _web_client(comp) -> AsyncClient:
    """Client whose searches use the result cache.

    ``GET /api/search`` without the CSRF token runs with ``record=False``, which
    neither reads nor fills the cache: a stale answer could not show up there.
    """
    app = _web_app(comp)
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Memtomem-CSRF": app.state.csrf_token},
    )


async def _search_ns(pipeline, query: str, namespace: str):
    results, _ = await pipeline.search(query, namespace=namespace)
    return results


async def _index_note(comp, mem_dir, filename: str, content: str, namespace: str) -> None:
    path = mem_dir / filename
    path.write_text(content, encoding="utf-8")
    stats = await comp.index_engine.index_file(path, namespace=namespace)
    assert not stats.errors


class TestMcpNamespaceCacheInvalidation:
    async def test_mem_ns_delete_invalidates_warmed_search_cache(self, mcp_env):
        app, comp, mem_dir, counter = mcp_env
        await _index_note(comp, mem_dir, "a.md", "# Alpha\n\nquasar delete target\n", "nsa")
        ctx = StubCtx(app)

        assert await _search_ns(comp.search_pipeline, "quasar", "nsa")
        assert "quasar delete target" in await mem_search(query="quasar", namespace="nsa", ctx=ctx)
        assert counter["calls"] == 0

        await mem_do(action="ns_delete", params={"namespace": "nsa"}, ctx=ctx)

        assert counter["calls"] == 1
        assert not await _search_ns(comp.search_pipeline, "quasar", "nsa")
        assert "quasar delete target" not in await mem_search(
            query="quasar", namespace="nsa", ctx=ctx
        )

    async def test_mem_ns_delete_noop_does_not_invalidate_cache(self, mcp_env):
        app, _comp, _mem_dir, counter = mcp_env
        ctx = StubCtx(app)

        out = await mem_ns_delete(namespace="missing", ctx=ctx)

        assert "Deleted 0 chunks" in out
        assert counter["calls"] == 0

    async def test_mem_ns_rename_invalidates_warmed_search_cache(self, mcp_env):
        app, comp, mem_dir, counter = mcp_env
        await _index_note(comp, mem_dir, "b.md", "# Beta\n\nnebulizer rename target\n", "nsb")
        ctx = StubCtx(app)

        assert await _search_ns(comp.search_pipeline, "nebulizer", "nsb")
        assert not await _search_ns(comp.search_pipeline, "nebulizer", "other")

        await mem_do(action="ns_rename", params={"old": "nsb", "new": "other"}, ctx=ctx)

        assert counter["calls"] == 1
        assert not await _search_ns(comp.search_pipeline, "nebulizer", "nsb")
        assert await _search_ns(comp.search_pipeline, "nebulizer", "other")

    async def test_mem_ns_rename_merge_dropping_only_duplicates_invalidates_cache(self, mcp_env):
        app, comp, _mem_dir, counter = mcp_env
        src = make_chunk(content="tangerine merge body", namespace="src-ns", source="shared.md")
        dst = make_chunk(content="tangerine merge body", namespace="dst-ns", source="shared.md")
        dst.content_hash = src.content_hash
        await comp.storage.upsert_chunks([src, dst])
        ctx = StubCtx(app)

        assert await _search_ns(comp.search_pipeline, "tangerine", "src-ns")

        out = await mem_ns_rename(old="src-ns", new="dst-ns", merge=True, ctx=ctx)

        assert "0 chunks moved" in out and "1 duplicate chunk(s) dropped" in out
        assert counter["calls"] == 1
        assert not await _search_ns(comp.search_pipeline, "tangerine", "src-ns")

    async def test_mem_ns_rename_metadata_only_does_not_invalidate_cache(self, mcp_env):
        app, comp, _mem_dir, counter = mcp_env
        await comp.storage.set_namespace_meta("meta-only", description="empty")
        ctx = StubCtx(app)

        out = await mem_ns_rename(old="meta-only", new="meta-renamed", ctx=ctx)

        assert "0 chunks moved, metadata row renamed" in out
        assert counter["calls"] == 0

    async def test_mem_ns_assign_invalidates_warmed_search_cache(self, mcp_env):
        app, comp, mem_dir, counter = mcp_env
        await _index_note(comp, mem_dir, "d.md", "# Delta\n\npulsar assign target\n", "nsd")
        ctx = StubCtx(app)

        assert await _search_ns(comp.search_pipeline, "pulsar", "nsd")
        assert not await _search_ns(comp.search_pipeline, "pulsar", "other")

        await mem_do(
            action="ns_assign",
            params={"namespace": "other", "old_namespace": "nsd"},
            ctx=ctx,
        )

        assert counter["calls"] == 1
        assert not await _search_ns(comp.search_pipeline, "pulsar", "nsd")
        assert await _search_ns(comp.search_pipeline, "pulsar", "other")

    async def test_mem_ns_assign_merge_dropping_only_duplicates_invalidates_cache(self, mcp_env):
        app, comp, _mem_dir, counter = mcp_env
        src = make_chunk(content="cobalt assign dup", namespace="src-ns", source="shared.md")
        dst = make_chunk(content="cobalt assign dup", namespace="dst-ns", source="shared.md")
        dst.content_hash = src.content_hash
        await comp.storage.upsert_chunks([src, dst])
        ctx = StubCtx(app)

        assert await _search_ns(comp.search_pipeline, "cobalt", "src-ns")

        out = await mem_ns_assign(
            namespace="dst-ns",
            old_namespace="src-ns",
            merge=True,
            ctx=ctx,
        )

        assert "Assigned 0 chunks" in out and "1 duplicate chunk(s) dropped" in out
        assert counter["calls"] == 1
        assert not await _search_ns(comp.search_pipeline, "cobalt", "src-ns")

    async def test_mem_ns_assign_noop_does_not_invalidate_cache(self, mcp_env):
        app, _comp, _mem_dir, counter = mcp_env
        ctx = StubCtx(app)

        out = await mem_ns_assign(namespace="other", old_namespace="nonexistent", ctx=ctx)

        assert "Assigned 0 chunks" in out
        assert counter["calls"] == 0

    @pytest.mark.parametrize("cancel", [False, True], ids=["search-during-flag", "cancelled"])
    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(lambda ctx: mem_ns_delete(namespace="src-ns", ctx=ctx), id="delete"),
            pytest.param(
                lambda ctx: mem_ns_rename(old="src-ns", new="dst-ns", merge=True, ctx=ctx),
                id="rename-merge",
            ),
            pytest.param(
                lambda ctx: mem_ns_assign(
                    namespace="dst-ns", old_namespace="src-ns", merge=True, ctx=ctx
                ),
                id="assign-merge",
            ),
        ],
    )
    async def test_cache_is_cleared_before_the_provenance_flag_is_written(
        self, mcp_env, monkeypatch, call, cancel
    ):
        """The rows are gone once the flag's write starts, so the cache must be too."""
        app, comp, _mem_dir, _counter = mcp_env
        src = make_chunk(content="cobalt flag order", namespace="src-ns", source="shared.md")
        dst = make_chunk(content="cobalt flag order", namespace="dst-ns", source="shared.md")
        dst.content_hash = src.content_hash
        await comp.storage.upsert_chunks([src, dst])
        ctx = StubCtx(app)
        await mem_session_start(ctx=ctx)
        assert await _search_ns(comp.search_pipeline, "cobalt", "src-ns")

        entered, release = asyncio.Event(), asyncio.Event()
        real_update = comp.storage.update_session_metadata

        async def held_update(*args, **kwargs):
            entered.set()
            await release.wait()
            return await real_update(*args, **kwargs)

        monkeypatch.setattr(comp.storage, "update_session_metadata", held_update)
        task = asyncio.create_task(call(ctx))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            if cancel:
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not await _search_ns(comp.search_pipeline, "cobalt", "src-ns")
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


class TestWebNamespaceCacheInvalidation:
    async def test_web_delete_namespace_invalidates_warmed_search_cache(self, mcp_env):
        _app, comp, mem_dir, counter = mcp_env
        await _index_note(comp, mem_dir, "web_del.md", "# WebDel\n\nzephyr web delete\n", "wdel")

        async with _web_client(comp) as client:
            before = await client.get("/api/search", params={"q": "zephyr", "namespace": "wdel"})
            assert before.status_code == 200
            assert len(before.json()["results"]) == 1

            resp = await client.delete("/api/namespaces/wdel")
            assert resp.status_code == 200
            assert resp.json()["deleted"] == 1
            assert counter["calls"] == 1

            after = await client.get("/api/search", params={"q": "zephyr", "namespace": "wdel"})
            assert after.status_code == 200
            assert after.json()["results"] == []

    async def test_web_delete_missing_namespace_does_not_invalidate_cache(self, mcp_env):
        _app, comp, _mem_dir, counter = mcp_env

        async with _web_client(comp) as client:
            resp = await client.delete("/api/namespaces/missing")
            assert resp.status_code == 200
            assert resp.json()["deleted"] == 0
            assert counter["calls"] == 0

    async def test_web_rename_namespace_invalidates_warmed_search_cache(self, mcp_env):
        _app, comp, mem_dir, counter = mcp_env
        await _index_note(comp, mem_dir, "web_ren.md", "# WebRen\n\nberyl web rename\n", "wsrc")

        async with _web_client(comp) as client:
            before_old = await client.get("/api/search", params={"q": "beryl", "namespace": "wsrc"})
            before_new = await client.get("/api/search", params={"q": "beryl", "namespace": "wdst"})
            assert len(before_old.json()["results"]) == 1
            assert before_new.json()["results"] == []

            resp = await client.post("/api/namespaces/wsrc/rename", json={"new_name": "wdst"})
            assert resp.status_code == 200
            assert counter["calls"] == 1

            after_old = await client.get("/api/search", params={"q": "beryl", "namespace": "wsrc"})
            after_new = await client.get("/api/search", params={"q": "beryl", "namespace": "wdst"})
            assert after_old.json()["results"] == []
            assert len(after_new.json()["results"]) == 1

    async def test_web_rename_merge_dropping_only_duplicates_invalidates_cache(self, mcp_env):
        _app, comp, _mem_dir, counter = mcp_env
        src = make_chunk(content="saffron web merge", namespace="wsrc", source="shared.md")
        dst = make_chunk(content="saffron web merge", namespace="wdst", source="shared.md")
        dst.content_hash = src.content_hash
        await comp.storage.upsert_chunks([src, dst])

        async with _web_client(comp) as client:
            before = await client.get("/api/search", params={"q": "saffron", "namespace": "wsrc"})
            assert len(before.json()["results"]) == 1

            resp = await client.post(
                "/api/namespaces/wsrc/rename",
                json={"new_name": "wdst", "merge": True},
            )
            assert resp.status_code == 200
            assert resp.json()["duplicates_dropped"] == 1
            assert counter["calls"] == 1

            after = await client.get("/api/search", params={"q": "saffron", "namespace": "wsrc"})
            assert after.json()["results"] == []
