"""End-to-end multi-agent scenario tests.

Pins the four contracts the multi-agent guide promises by exercising
the real MCP tool surface (``mem_agent_register`` / ``mem_search`` /
``mem_agent_search`` / ``mem_agent_share`` / ``mem_session_start``)
and the LangGraph adapter against a real BM25-only component stack.
The unit tests in ``test_multi_agent.py`` and ``test_sessions.py``
already pin each helper's contract in isolation; this file checks that
the four pieces compose end-to-end without silently regressing.

Cases:

* **A — namespace isolation** (PR-1, #457): chunks in
  ``agent-runtime:alpha`` are excluded from ``mem_search`` results
  for an agent-blind caller; ``mem_agent_search`` (which pins the
  namespace) reaches them.
* **B — share trail** (PR-3, #458): ``mem_agent_share(target="shared")``
  copies the chunk into the shared namespace with a
  ``shared-from=<source-uuid>`` audit tag, and the receiving agent's
  ``mem_agent_search(include_shared=True)`` surfaces the copy.
* **C — session→agent_id inheritance** (PR-2, #459):
  ``mem_session_start(agent_id="planner")`` lets a subsequent
  ``mem_agent_search(agent_id=None)`` resolve to
  ``agent-runtime:planner,shared`` without the caller repeating the
  identity.
* **D — LangGraph adapter** (PR-4, #460):
  ``MemtomemStore.start_agent_session("planner")`` binds the agent
  scope so ``add()`` defaults to ``agent-runtime:planner`` and
  ``search(include_shared=True)`` returns planner+shared only.
* **E — mem_add session inheritance** (G1, RFC option B):
  After ``mem_session_start(agent_id="planner")``, plain
  ``mem_add(content=...)`` writes to ``agent-runtime:planner``
  (not ``default``), matching the contract the public page
  advertises. Pre-multi-agent (no session) callers fall back to
  ``app.current_namespace`` unchanged.
* **G — unbound session write routing** (#1875): the *inverse* of E.
  ``mem_session_start()`` with no ``agent_id`` binds no agent, so
  ``mem_add`` routes as it would with no session at all — under this
  fixture's non-system ``team-default`` namespace that also means the
  entry stays findable by a plain ``mem_search``. Pre-fix the literal
  ``"default"`` was bound and the write vanished into the hidden
  ``agent-runtime:default``. Includes the recovery pin: that namespace
  stays readable through an explicit ``agent_id="default"``.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.constants import (
    AGENT_NAMESPACE_PREFIX,
    INVALID_OUTPUT_FORMAT_PREFIX,
    SHARED_NAMESPACE,
)
from memtomem.server.context import AppContext
from memtomem.server.tools.multi_agent import (
    _SHARED_FROM_TAG_PREFIX,
    mem_agent_register,
    mem_agent_search,
    mem_agent_share,
)
from memtomem.server.tools.search import mem_search
from memtomem.server.tools.session import mem_session_end, mem_session_start

from helpers import StubCtx, isolate_memtomem_env, make_chunk


# ── Case A — namespace isolation (PR-1) ─────────────────────────────────


class TestCaseAIsolation:
    """End-to-end: register two agents, seed alpha's private chunk, and
    verify that the agent-blind ``mem_search`` cannot see it while
    ``mem_agent_search(agent_id="alpha")`` (or beta) reaches it as
    expected.
    """

    @pytest.mark.asyncio
    async def test_default_search_hides_other_agents_private_chunks(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="alpha", description="planner role", ctx=ctx)  # type: ignore[arg-type]
        await mem_agent_register(agent_id="beta", description="coder role", ctx=ctx)  # type: ignore[arg-type]

        # Seed a chunk in alpha's private namespace and a public one.
        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "alpha private secret architecture decision",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
                ),
                make_chunk("public note about architecture", namespace="default"),
            ]
        )

        # An agent-blind ``mem_search`` (namespace=None) must skip the
        # alpha-private chunk because ``agent-runtime:`` is in
        # ``system_namespace_prefixes``.
        out = await mem_search(query="architecture", top_k=10, ctx=ctx)  # type: ignore[arg-type]
        assert "public note about architecture" in out
        assert "alpha private secret" not in out

    @pytest.mark.asyncio
    async def test_explicit_agent_search_reaches_private_chunks(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]
        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "alpha private architecture decision",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
                ),
            ]
        )

        # ``mem_agent_search`` pins the namespace and bypasses the
        # default isolation gate.
        out = await mem_agent_search(query="architecture", agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]
        assert "alpha private architecture" in out


# ── Case B — share trail (PR-3) ─────────────────────────────────────────


class TestCaseBShareTrail:
    """End-to-end: alpha's chunk is shared into ``shared``, beta's
    ``mem_agent_search(include_shared=True)`` finds the copy, and the
    copy carries the ``shared-from=<alpha-uuid>`` audit tag.
    """

    @pytest.mark.asyncio
    async def test_share_copies_chunk_with_audit_tag(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]
        await mem_agent_register(agent_id="beta", ctx=ctx)  # type: ignore[arg-type]

        # Seed alpha's chunk and capture its UUID for the audit assertion.
        source = make_chunk(
            "shared knowledge about our cache strategy",
            tags=("cache", "decision"),
            namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
        )
        await comp.storage.upsert_chunks([source])
        source_uuid = str(source.id)

        await mem_agent_share(  # type: ignore[arg-type]
            chunk_id=source_uuid, target=SHARED_NAMESPACE, ctx=ctx
        )

        # Inspect the shared namespace directly: there should be a copy
        # with the audit tag and original tags carried over. The strong
        # check is the copy below; we deliberately don't pin the
        # ``mem_agent_share`` return-string format so cosmetic phrasing
        # changes don't break this test.
        shared_chunks = []
        for ns, _count in await comp.storage.list_namespaces():
            if ns == SHARED_NAMESPACE:
                # Pull all chunks under the shared namespace via search
                # pipeline (BM25 on the shared content).
                results, _ = await comp.search_pipeline.search(
                    query="cache strategy",
                    top_k=10,
                    namespace=SHARED_NAMESPACE,
                )
                shared_chunks = [r.chunk for r in results]
        assert len(shared_chunks) >= 1, "expected at least one shared copy"
        copy = shared_chunks[0]
        assert copy.id != source.id, "share must produce a fresh UUID, not reuse the source"
        # The chunker now promotes the per-entry ``> tags: [...]``
        # blockquote header into ``ChunkMetadata.tags`` and strips it
        # from chunk content (so it does not leak into BM25 / embedding
        # inputs). Both the inherited source tags and the
        # ``shared-from=<src>`` audit tag therefore live in
        # ``metadata.tags``; the chunk content carries only the body.
        assert f"{_SHARED_FROM_TAG_PREFIX}{source_uuid}" in copy.metadata.tags
        assert "cache" in copy.metadata.tags
        assert "decision" in copy.metadata.tags
        assert "cache strategy" in copy.content

        # Forward direction of the round-trip: ``mem_search`` filtered by
        # the audit tag must surface the share copy. ``tag_filter`` is set
        # membership against ``metadata.tags`` (search/pipeline.py:365–366),
        # so this exercises that the write path put the audit tag where
        # the search path looks for it.
        filter_results, _ = await comp.search_pipeline.search(
            query="cache strategy",
            top_k=10,
            namespace=SHARED_NAMESPACE,
            tag_filter=f"{_SHARED_FROM_TAG_PREFIX}{source_uuid}",
        )
        filter_ids = {r.chunk.id for r in filter_results}
        assert copy.id in filter_ids, "tag_filter must return the share copy"
        # Source lives in alpha's private namespace and is not in the
        # shared scope of this query — verify it is filtered out.
        assert source.id not in filter_ids

        # Structured provenance link (PR-2 of the chunk_links series).
        # The markdown ``shared-from=`` tag above is preserved for
        # humans + back-fill; the ``chunk_links`` row is what structured
        # queries (fanout, provenance walk) use.
        link = await comp.storage.get_chunk_link(copy.id)
        assert link is not None, "mem_agent_share must record a chunk_links row"
        assert link.source_id == source.id
        assert link.target_id == copy.id
        assert link.link_type == "shared"
        assert link.namespace_target == SHARED_NAMESPACE

    @pytest.mark.asyncio
    async def test_receiving_agent_sees_shared_copy(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]
        await mem_agent_register(agent_id="beta", ctx=ctx)  # type: ignore[arg-type]

        source = make_chunk(
            "alpha discovers the database connection pool tuning",
            namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
        )
        await comp.storage.upsert_chunks([source])
        await mem_agent_share(  # type: ignore[arg-type]
            chunk_id=str(source.id), target=SHARED_NAMESPACE, ctx=ctx
        )

        # Beta searches with include_shared=True (default). The shared
        # copy must surface; beta's own private chunks (none) do not.
        out = await mem_agent_search(  # type: ignore[arg-type]
            query="connection pool", agent_id="beta", include_shared=True, ctx=ctx
        )
        assert "connection pool" in out

        # Without include_shared, beta sees nothing — its private
        # namespace is empty.
        out_no_shared = await mem_agent_search(  # type: ignore[arg-type]
            query="connection pool", agent_id="beta", include_shared=False, ctx=ctx
        )
        assert "No results found" in out_no_shared

    @pytest.mark.asyncio
    async def test_dropping_shared_with_no_agent_is_refused_against_real_rows(
        self, bm25_only_components
    ):
        """#2296, checked against rows rather than against an argument.

        The bug was that ``include_shared=False`` with no agent answered "no
        filter", and an unpinned search reaches ``shared`` — so the caller got
        back the very bucket they excluded. Asserting ``namespace=None`` is
        what let that through, because ``None`` was a correct argument and a
        wrong outcome. So this puts a real, findable row in ``shared`` first
        and then asserts the text of that row is not in the answer.
        """
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "the database connection pool tuning notes",
                    namespace=SHARED_NAMESPACE,
                )
            ]
        )

        # No agent_id and no session binding: nothing resolves an agent.
        reachable = await mem_agent_search(  # type: ignore[arg-type]
            query="connection pool", agent_id=None, include_shared=True, ctx=ctx
        )
        assert "connection pool" in reachable, (
            "the row must be reachable by an unpinned search, or the assertion "
            "below would pass for the wrong reason"
        )

        out = await mem_agent_search(  # type: ignore[arg-type]
            query="connection pool", agent_id=None, include_shared=False, ctx=ctx
        )
        assert "connection pool" not in out
        assert "include_shared=False needs a resolved agent" in out

    def test_share_title_hierarchy_integration_across_surfaces(self, tmp_path, monkeypatch):
        """#3470: end-to-end integration test across mem_agent_share and mm agent share.

        Pins:
        1. Markdown heading markers (## ) are stripped on both surfaces, so copy
           headings become '## Shared: Cache decision', not '## Shared: ## Cache decision'.
        2. Re-sharing a copy through either surface collapses 'Shared: ' without
           stacking prefixes.
        3. Markdown headings containing '#' (e.g. '## # of users') keep the text.
        4. Non-markdown hierarchy entries (JSON key '# cache', reST title '# cache')
           preserve their leading '# '.
        """
        import asyncio

        from memtomem.config import Mem2MemConfig
        from memtomem.server.component_factory import close_components, create_components

        isolate_memtomem_env(monkeypatch)

        db_path = tmp_path / "bm25.db"
        mem_dir = tmp_path / "memories"
        mem_dir.mkdir(exist_ok=True)

        config = Mem2MemConfig()
        config.storage.sqlite_path = db_path
        config.indexing.memory_dirs = [mem_dir]
        config.embedding.dimension = 1024
        config.search.enable_dense = False

        comp = asyncio.run(create_components(config))

        try:
            app = AppContext.from_components(comp)
            ctx = StubCtx(app)

            @asynccontextmanager
            async def fake_components():
                yield comp

            monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
            monkeypatch.setattr(
                "memtomem.runtime.project_context._resolve_project_context_root", lambda comp: None
            )

            runner = CliRunner()
            db = comp.storage._get_db()

            # 1. Markdown file indexed and shared via mem_agent_share (MCP)
            md_file = mem_dir / "note.md"
            md_file.write_text("## Cache decision\n\nCache body text\n", encoding="utf-8")
            asyncio.run(comp.index_engine.index_file(md_file, ingress_guarded=True))
            row = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE source_file = ?", (str(md_file),)
            ).fetchone()
            source_id = row[0]
            assert json.loads(row[1]) == ["## Cache decision"]

            res_mcp = asyncio.run(
                mem_agent_share(chunk_id=source_id, target=SHARED_NAMESPACE, ctx=ctx)  # type: ignore[arg-type]
            )
            assert res_mcp.startswith("Shared to namespace")

            mcp_copy = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE namespace = ? AND content LIKE '%Cache body text%'",
                (SHARED_NAMESPACE,),
            ).fetchone()
            assert json.loads(mcp_copy[1]) == ["## Shared: Cache decision"]

            # Re-share via mem_agent_share: prefix collapses cleanly
            res_mcp_reshare = asyncio.run(
                mem_agent_share(chunk_id=mcp_copy[0], target=SHARED_NAMESPACE, ctx=ctx)  # type: ignore[arg-type]
            )
            assert res_mcp_reshare.startswith("Shared to namespace")
            mcp_copy_2 = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE namespace = ? AND id != ? AND content LIKE '%Cache body text%'",
                (SHARED_NAMESPACE, mcp_copy[0]),
            ).fetchone()
            assert json.loads(mcp_copy_2[1]) == ["## Shared: Cache decision"]

            # 2. Markdown file indexed and shared via mm agent share (CLI)
            cli_md_file = mem_dir / "cli_note.md"
            cli_md_file.write_text("## CLI Cache decision\n\nCLI body text\n", encoding="utf-8")
            asyncio.run(comp.index_engine.index_file(cli_md_file, ingress_guarded=True))
            cli_source_row = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE source_file = ?",
                (str(cli_md_file),),
            ).fetchone()
            assert json.loads(cli_source_row[1]) == ["## CLI Cache decision"]

            res_cli = runner.invoke(
                cli, ["agent", "share", cli_source_row[0], "--target", SHARED_NAMESPACE]
            )
            assert res_cli.exit_code == 0, res_cli.output

            cli_copy = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE namespace = ? AND content LIKE '%CLI body text%'",
                (SHARED_NAMESPACE,),
            ).fetchone()
            assert json.loads(cli_copy[1]) == ["## Shared: CLI Cache decision"]

            # Re-share via mm agent share (CLI): prefix collapses cleanly
            res_cli_reshare = runner.invoke(
                cli, ["agent", "share", cli_copy[0], "--target", SHARED_NAMESPACE]
            )
            assert res_cli_reshare.exit_code == 0, res_cli_reshare.output
            cli_copy_2 = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE namespace = ? AND id != ? AND content LIKE '%CLI body text%'",
                (SHARED_NAMESPACE, cli_copy[0]),
            ).fetchone()
            assert json.loads(cli_copy_2[1]) == ["## Shared: CLI Cache decision"]

            # 3. Markdown with '#' in heading text: '## # of users'
            users_file = mem_dir / "users.md"
            users_file.write_text("## # of users\n\nUser count text\n", encoding="utf-8")
            asyncio.run(comp.index_engine.index_file(users_file, ingress_guarded=True))
            users_source = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE source_file = ?", (str(users_file),)
            ).fetchone()
            assert json.loads(users_source[1]) == ["## # of users"]

            res_users = runner.invoke(
                cli, ["agent", "share", users_source[0], "--target", SHARED_NAMESPACE]
            )
            assert res_users.exit_code == 0, res_users.output
            users_copy = db.execute(
                "SELECT heading_hierarchy FROM chunks WHERE namespace = ? AND content LIKE '%User count text%'",
                (SHARED_NAMESPACE,),
            ).fetchone()
            assert json.loads(users_copy[0]) == ["## Shared: # of users"]

            # 4. Structured JSON: key '# cache' must survive
            json_file = mem_dir / "settings.json"
            json_file.write_text(json.dumps({"# cache": "fast memory settings"}), encoding="utf-8")
            asyncio.run(comp.index_engine.index_file(json_file, ingress_guarded=True))
            json_source = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE source_file = ?", (str(json_file),)
            ).fetchone()
            assert json.loads(json_source[1]) == ["settings", "# cache"]

            res_json = runner.invoke(
                cli, ["agent", "share", json_source[0], "--target", SHARED_NAMESPACE]
            )
            assert res_json.exit_code == 0, res_json.output
            json_copy = db.execute(
                "SELECT heading_hierarchy FROM chunks WHERE namespace = ? AND content LIKE '%fast memory settings%'",
                (SHARED_NAMESPACE,),
            ).fetchone()
            assert json.loads(json_copy[0]) == ["## Shared: settings > # cache"]

            # 5. reST file: section title with '# cache' must survive
            rst_file = mem_dir / "notes.rst"
            rst_file.write_text(
                "Section: # cache\n================\nRestructured text body.\n",
                encoding="utf-8",
            )
            asyncio.run(comp.index_engine.index_file(rst_file, ingress_guarded=True))
            rst_source = db.execute(
                "SELECT id, heading_hierarchy FROM chunks WHERE source_file = ?", (str(rst_file),)
            ).fetchone()
            assert json.loads(rst_source[1]) == ["Section: # cache"]

            res_rst = runner.invoke(
                cli, ["agent", "share", rst_source[0], "--target", SHARED_NAMESPACE]
            )
            assert res_rst.exit_code == 0, res_rst.output
            rst_copy = db.execute(
                "SELECT heading_hierarchy FROM chunks WHERE namespace = ? AND content LIKE '%Restructured text body.%'",
                (SHARED_NAMESPACE,),
            ).fetchone()
            assert json.loads(rst_copy[0]) == ["## Shared: Section: # cache"]
        finally:
            asyncio.run(close_components(comp))


# ── Case C — session→agent_id inheritance (PR-2) ────────────────────────


class TestCaseCSessionInheritance:
    """End-to-end: after ``mem_session_start(agent_id="planner")``,
    ``mem_agent_search(agent_id=None)`` resolves to the planner's
    namespace + shared without the caller repeating the identity.
    """

    @pytest.mark.asyncio
    async def test_search_inherits_agent_id_from_session(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]

        # Seed planner's private chunk and a chunk in someone else's
        # namespace; the second must NOT surface even though
        # include_shared=True (it isn't shared).
        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "planner roadmap for Q3 release",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}planner",
                ),
                make_chunk(
                    "coder Q3 implementation notes",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}coder",
                ),
            ]
        )

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            assert app.current_agent_id == "planner"

            # No agent_id passed — the search must inherit "planner"
            # from the session context.
            out = await mem_agent_search(query="Q3", agent_id=None, ctx=ctx)  # type: ignore[arg-type]
            assert "planner roadmap" in out
            assert "coder Q3" not in out, "coder's namespace must not leak in"
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]
        # End resets the binding.
        assert app.current_agent_id is None

    @pytest.mark.asyncio
    async def test_explicit_agent_id_overrides_session_binding(self, bm25_only_components):
        """Explicit ``agent_id`` arg wins over the session-bound id."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_agent_register(agent_id="coder", ctx=ctx)  # type: ignore[arg-type]

        await comp.storage.upsert_chunks(
            [
                make_chunk("planner private only", namespace=f"{AGENT_NAMESPACE_PREFIX}planner"),
                make_chunk("coder private only", namespace=f"{AGENT_NAMESPACE_PREFIX}coder"),
            ]
        )

        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            # Explicit agent_id="coder" overrides the planner session.
            out = await mem_agent_search(query="private", agent_id="coder", ctx=ctx)  # type: ignore[arg-type]
            assert "coder private" in out
            assert "planner private" not in out
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]


# ── Case D — LangGraph adapter (PR-4) ───────────────────────────────────


class TestCaseDLangGraphAdapter:
    """End-to-end: ``MemtomemStore.start_agent_session("planner")``
    binds the agent so ``add()`` defaults to ``agent-runtime:planner``
    and ``search(include_shared=True)`` returns planner-private +
    shared only — never another agent's private namespace.
    """

    @pytest.mark.asyncio
    async def test_start_agent_session_binds_namespace_for_add_and_search(
        self, tmp_path, monkeypatch
    ):
        from memtomem.integrations.langgraph import MemtomemStore

        db_path = tmp_path / "lg.db"
        mem_dir = tmp_path / "lg_memories"
        mem_dir.mkdir()

        isolate_memtomem_env(monkeypatch)

        store = MemtomemStore(
            config_overrides={
                "storage": {"sqlite_path": db_path},
                "indexing": {"memory_dirs": [Path(mem_dir)]},
                "embedding": {"dimension": 1024},
                "search": {"enable_dense": False},
            }
        )
        try:
            await store.start_agent_session("planner")
            assert store._current_agent_id == "planner"

            # Seed a competing agent's private chunk via raw storage so
            # we can verify the search filter excludes it. ``store.add``
            # has no ``namespace=`` override that lets us write outside
            # the bound agent's namespace from this side, so we reach
            # through ``_ensure_init`` to the underlying components for
            # this seeding step only.
            comp = await store._ensure_init()  # type: ignore[attr-defined]
            await comp.storage.upsert_chunks(
                [
                    make_chunk(
                        "coder unrelated private notes about caching",
                        namespace=f"{AGENT_NAMESPACE_PREFIX}coder",
                    ),
                    make_chunk(
                        "shared best-practice about caching",
                        namespace=SHARED_NAMESPACE,
                    ),
                ]
            )

            # ``add()`` with namespace=None defaults to the bound agent
            # namespace — verify by inspecting where the chunk lands.
            await store.add("planner notes about caching pipeline", tags=["cache"])
            ns_counts = dict(await comp.storage.list_namespaces())
            assert ns_counts.get(f"{AGENT_NAMESPACE_PREFIX}planner", 0) >= 1, (
                "store.add should default to the bound agent's private namespace"
            )

            # ``search(include_shared=True)`` returns planner private
            # plus shared, but NOT coder private.
            results = await store.search("caching", include_shared=True)
            namespaces = {r["namespace"] for r in results}
            assert f"{AGENT_NAMESPACE_PREFIX}planner" in namespaces
            assert SHARED_NAMESPACE in namespaces
            assert f"{AGENT_NAMESPACE_PREFIX}coder" not in namespaces
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_search_include_shared_true_without_agent_session_raises(
        self, tmp_path, monkeypatch
    ):
        """Pin the explicit ``ValueError`` for the silent-fallback guard."""
        from memtomem.integrations.langgraph import MemtomemStore

        db_path = tmp_path / "lg2.db"
        mem_dir = tmp_path / "lg2_memories"
        mem_dir.mkdir()

        isolate_memtomem_env(monkeypatch)

        store = MemtomemStore(
            config_overrides={
                "storage": {"sqlite_path": db_path},
                "indexing": {"memory_dirs": [Path(mem_dir)]},
                "embedding": {"dimension": 1024},
                "search": {"enable_dense": False},
            }
        )
        try:
            # No start_agent_session call → _current_agent_id is None.
            assert store._current_agent_id is None

            with pytest.raises(ValueError, match="active agent session"):
                await store.search("anything", include_shared=True)
        finally:
            await store.close()


# ── Case E — mem_add inherits agent_id from session (G1, RFC option B) ──


class TestCaseEMemAddSessionInheritance:
    """End-to-end: after ``mem_session_start(agent_id="planner")``, a
    plain ``mem_add(content=...)`` writes to ``agent-runtime:planner``
    instead of ``default``. This is the gap the public page advertised
    but the MCP path didn't deliver before option B (G1 RFC).

    The matching read path stays on ``mem_agent_search`` —
    ``mem_search`` is intentionally out of scope for G1.
    """

    @pytest.mark.asyncio
    async def test_mem_add_inherits_agent_id_from_session(self, bm25_only_components):
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(content="auth flow: JWT in cookie", ctx=ctx)  # type: ignore[arg-type]
            # The resolved namespace is now visible to the caller —
            # surfacing the resolution makes the new contract observable.
            assert "agent-runtime:planner" in result

            # And the chunks themselves landed in the agent's namespace,
            # so a follow-up `mem_agent_search` reaches them.
            out = await mem_agent_search(query="JWT", agent_id=None, ctx=ctx)  # type: ignore[arg-type]
            assert "auth flow" in out
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_session_namespace_argument_does_not_redirect_the_write(
        self, bm25_only_components
    ):
        """``namespace=`` on ``mem_session_start`` re-points the session
        *record* only — it never becomes the inherited write namespace.

        The ``sessions`` category note (server/tools/meta.py) tells callers to
        pass ``namespace=`` on the write itself for exactly this reason, so the
        distinction is pinned as behaviour rather than left as prose. Asserting
        the write **and** the row: a regression that made the row's namespace
        win would otherwise be invisible from either side alone.
        """
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_session_start(agent_id="planner", namespace="custom-ns", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(content="session namespace probe", ctx=ctx)  # type: ignore[arg-type]
            assert "agent-runtime:planner" in result
            assert "custom-ns" not in result

            rows = await app.storage.list_sessions()
            active = next(r for r in rows if r["id"] == app.current_session_id)
            assert active["namespace"] == "custom-ns"
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_mem_batch_add_inherits_agent_id_from_session(self, bm25_only_components):
        from memtomem.server.tools.memory_crud import mem_batch_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_batch_add(
                entries=[
                    {"key": "Decision A", "value": "use cookie sessions"},
                    {"key": "Decision B", "value": "rotate tokens daily"},
                ],
                ctx=ctx,  # type: ignore[arg-type]
            )
            assert "agent-runtime:planner" in result

            out = await mem_agent_search(query="cookie", agent_id=None, ctx=ctx)  # type: ignore[arg-type]
            assert "use cookie sessions" in out
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_explicit_namespace_overrides_session_agent_id(self, bm25_only_components):
        """Explicit ``namespace=`` arg is the escape hatch — it wins
        over the session-bound agent_id, matching the priority chain
        documented on `_resolve_agent_namespace`.
        """
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(
                content="cross-team architecture note",
                namespace=SHARED_NAMESPACE,
                ctx=ctx,  # type: ignore[arg-type]
            )
            assert SHARED_NAMESPACE in result
            assert "agent-runtime:planner" not in result
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_no_session_falls_back_to_current_namespace(self, bm25_only_components):
        """Pre-multi-agent users (no `mem_session_start`) keep their
        legacy behavior: `mem_add` reads `app.current_namespace` (set
        by `mem_ns_set` historically) and falls back to the config
        default if neither is set. No regression against the old
        `effective_ns = namespace or app.current_namespace` path.
        """
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        # No session started → current_agent_id is None.
        assert app.current_agent_id is None
        # current_namespace stays at its construction default.
        app.current_namespace = "team-notes"

        result = await mem_add(content="legacy path note", ctx=ctx)  # type: ignore[arg-type]
        assert "team-notes" in result
        assert "agent-runtime:" not in result

    @pytest.mark.asyncio
    async def test_session_agent_id_overrides_legacy_current_namespace(self, bm25_only_components):
        """G1 BREAKING case: when both ``mem_ns_set`` (current_namespace)
        and ``mem_session_start`` (current_agent_id) are set in the same
        session, the agent_id wins. CHANGELOG documents this as the only
        behavior change for the rare combination of legacy and
        multi-agent state; this test pins the contract so a future
        refactor of the priority chain cannot silently revert it."""
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        # Legacy axis: mem_ns_set-style binding from a pre-multi-agent
        # workflow that the user has continued to keep around.
        app.current_namespace = "team-notes"

        await mem_agent_register(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        await mem_session_start(agent_id="planner", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(content="design decision", ctx=ctx)  # type: ignore[arg-type]
            # Agent scope wins over the legacy current_namespace.
            assert "agent-runtime:planner" in result
            assert "team-notes" not in result
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]


# ── Case G — unbound session does not hijack write routing (#1875) ───


@pytest.fixture
async def custom_default_ns_components(tmp_path, monkeypatch):
    """``bm25_only_components`` with a **distinctive** default namespace.

    The shared fixture leaves ``default_namespace == "default"``, which
    cannot tell "landed in the configured default" apart from "landed in
    the literal string ``default``" — an assertion against it would
    false-green the contract this case is about.
    """
    from memtomem.config import Mem2MemConfig
    from memtomem.server.component_factory import close_components, create_components

    isolate_memtomem_env(monkeypatch)

    mem_dir = tmp_path / "memories"
    mem_dir.mkdir(exist_ok=True)

    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "bm25-custom-ns.db"
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.dimension = 1024
    config.search.enable_dense = False
    config.namespace.default_namespace = "team-default"

    comp = await create_components(config)
    try:
        yield comp, mem_dir
    finally:
        await close_components(comp)


class TestCaseGUnboundSessionWriteRouting:
    """A session that names no agent must not redirect writes.

    Before #1875 ``mem_session_start`` defaulted ``agent_id`` to the
    literal ``"default"`` and bound it unconditionally, so every
    subsequent ``mem_add`` landed in ``agent-runtime:default``. That
    prefix is a default *system* prefix, so the caller could not find
    their own entry with a plain ``mem_search`` — the write was
    effectively swallowed. The counter-case (a named agent still routes
    to ``agent-runtime:<id>``) is Case E above.
    """

    @pytest.mark.asyncio
    async def test_unbound_session_writes_to_configured_default(self, custom_default_ns_components):
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = custom_default_ns_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(content="unbound session probe alpha", ctx=ctx)  # type: ignore[arg-type]
            assert "agent-runtime:default" not in result
            assert "team-default" in result

            chunks = await comp.storage.recall_chunks(limit=50)
            namespaces = {c.metadata.namespace for c in chunks}
            assert namespaces == {"team-default"}, namespaces

            # The assertion that encodes the actual harm: an unpinned
            # search finds the entry. The three above would all pass
            # under a cosmetic fix that only changed the display string.
            out = await mem_search(query="unbound session probe", ctx=ctx)  # type: ignore[arg-type]
            assert "unbound session probe alpha" in out
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_explicit_default_agent_id_is_also_unbound(self, custom_default_ns_components):
        """``agent_id="default"`` is the reserved sentinel, not an agent —
        the shipped instructions taught that spelling, so the explicit
        form must behave like the omitted one."""
        from memtomem.server.tools.memory_crud import mem_add

        comp, _ = custom_default_ns_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_session_start(agent_id="default", ctx=ctx)  # type: ignore[arg-type]
        try:
            result = await mem_add(content="explicit default probe beta", ctx=ctx)  # type: ignore[arg-type]
            assert "agent-runtime:default" not in result
            assert "team-default" in result
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_unbound_session_agent_search_is_unpinned(self, bm25_only_components):
        """Read-side knock-on of #1875, pinned so it is not a surprise.

        With no agent bound, ``_resolve_agent_namespace`` returns
        ``None`` and ``mem_agent_search`` therefore runs *unpinned*
        instead of scoping to ``agent-runtime:default,shared``. That is a
        read-scope **widening** — the same axis the fix is careful about
        elsewhere — so it gets an explicit pin: an unbound
        ``mem_agent_search`` sees what a plain ``mem_search`` sees, and
        in particular still cannot see another agent's private chunks
        (the system-prefix filter, not the agent binding, is what keeps
        those hidden).
        """
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await comp.storage.upsert_chunks(
            [
                make_chunk("public widening probe", namespace="default"),
                make_chunk(
                    "alpha private widening probe",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
                ),
            ]
        )

        await mem_session_start(ctx=ctx)  # type: ignore[arg-type]
        try:
            out = await mem_agent_search(query="widening probe", agent_id=None, ctx=ctx)  # type: ignore[arg-type]
            assert "public widening probe" in out
            assert "alpha private widening probe" not in out
        finally:
            await mem_session_end(ctx=ctx)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_agent_runtime_default_stays_readable(self, bm25_only_components):
        """Recovery path for data written under the old routing.

        ``agent-runtime:default`` is reserved only at *binding* surfaces.
        There is no namespace-rename primitive, so an explicit
        ``agent_id="default"`` read is the only way back to chunks that
        landed there pre-#1875 — rejecting it would strand them.
        """
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "legacy note stranded by the old routing",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}default",
                ),
            ]
        )

        # Hidden from a plain search (that is the harm being fixed)...
        plain = await mem_search(query="stranded", ctx=ctx)  # type: ignore[arg-type]
        assert "legacy note" not in plain

        # ...but still reachable with an explicit agent_id.
        out = await mem_agent_search(query="stranded", agent_id="default", ctx=ctx)  # type: ignore[arg-type]
        assert "legacy note" in out


# ── Case F — mem_agent_search output_format parity with mem_search ───
class TestCaseFOutputFormat:
    """``mem_agent_search`` must accept the same ``output_format`` knob
    that ``mem_search`` / ``mem_recall`` already expose, so a caller can
    capture ``chunk_id`` from a multi-agent search without round-tripping
    through ``mem_search(namespace=...)``.

    Pre-fix the parameter was missing, which forced agents to retry with
    ``output_format``/``verbose`` kwargs and trip ``InvalidParameter``
    before falling back. Surfaced during the 2026-04-26 multi-agent test
    scenario rehearsal (memtomem-docs#17).
    """

    @pytest.mark.asyncio
    async def test_structured_output_returns_json_with_chunk_id(self, bm25_only_components):
        """``output_format="structured"`` returns parseable JSON whose
        result objects expose the ``chunk_id`` field directly — the
        contract callers need to capture UUIDs without scraping
        compact-format text."""
        import json

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "alpha private structured probe",
                    namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
                ),
            ]
        )

        out = await mem_agent_search(  # type: ignore[arg-type]
            query="structured probe",
            agent_id="alpha",
            output_format="structured",
            ctx=ctx,
        )

        # Must parse as JSON and surface chunk_id on each result.
        payload = json.loads(out)
        assert "results" in payload
        assert len(payload["results"]) >= 1
        assert "chunk_id" in payload["results"][0]
        # #1767 parity with mem_search: the payload names the score scale.
        # BM25-only components take the single-retriever passthrough, so
        # the base scale is "bm25"; no reranker is wired → no model key.
        assert payload["score_scale"] == "bm25"
        assert "reranker" not in payload
        # Empty-result branch also returns valid JSON shape for the
        # structured path (consumers can rely on the schema).
        empty = await mem_agent_search(  # type: ignore[arg-type]
            query="no-such-query-zzz",
            agent_id="alpha",
            output_format="structured",
            ctx=ctx,
        )
        empty_payload = json.loads(empty)
        assert empty_payload["results"] == []
        assert "score_scale" not in empty_payload  # no scores → no scale key

    @pytest.mark.asyncio
    async def test_verbose_output_includes_full_uuid(self, bm25_only_components):
        """``output_format="verbose"`` puts the full chunk UUID in the
        rendered text — the human-readable counterpart to ``structured``."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        chunk = make_chunk(
            "alpha verbose probe",
            namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
        )
        await comp.storage.upsert_chunks([chunk])

        out = await mem_agent_search(  # type: ignore[arg-type]
            query="verbose probe",
            agent_id="alpha",
            output_format="verbose",
            ctx=ctx,
        )

        # Verbose format embeds the full UUID alongside score/path.
        assert str(chunk.id) in out

    @pytest.mark.asyncio
    async def test_compact_default_unchanged(self, bm25_only_components):
        """The default ``"compact"`` form keeps the pre-fix behaviour:
        no UUID for a match shown whole, ``Found N results`` header. Pinned so a
        future change to the default doesn't quietly break callers that
        relied on the compact shape."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        chunk = make_chunk(
            "alpha compact probe",
            namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
        )
        await comp.storage.upsert_chunks([chunk])

        out = await mem_agent_search(  # type: ignore[arg-type]
            query="compact probe",
            agent_id="alpha",
            ctx=ctx,
        )

        assert "Found" in out and "results" in out
        # Compact form must NOT leak the UUID — that's the contract that
        # makes ``structured``/``verbose`` opt-in rather than the default.
        assert str(chunk.id) not in out

    @pytest.mark.asyncio
    async def test_invalid_output_format_returns_error(self, bm25_only_components):
        """Out-of-set values short-circuit before any storage read so a
        typo in the kwarg cannot silently fall back to compact and hide
        the mistake. Mirrors ``mem_search``'s validation at
        ``search.py:65-66``."""
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        out = await mem_agent_search(  # type: ignore[arg-type]
            query="anything",
            agent_id="alpha",
            output_format="json",  # type: ignore[arg-type]
            ctx=ctx,
        )

        assert "Error" in out and INVALID_OUTPUT_FORMAT_PREFIX in out

    @pytest.mark.asyncio
    async def test_structured_surfaces_archive_hint_when_unbound(self, bm25_only_components):
        """Structured payload must include the archive-filter hint when the
        caller hits the un-pinned path (no agent_id, no session, no legacy
        ``current_namespace``). Without this wire-in ``mem_agent_search``
        would silently drop hints that ``mem_search`` surfaces — breaking
        semantic parity between the two structured outputs.
        """
        import json

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        archived = make_chunk(
            "archived note about pipelines",
            namespace="archive:old",
        )
        await comp.storage.upsert_chunks([archived])

        # No agent_id, no session, no current_namespace — ns_filter
        # resolves to None and the pipeline's system_namespace_prefixes
        # filter engages. Mirrors the un-pinned-search shape that
        # mem_search exercises in test_trust_ux.
        out = await mem_agent_search(  # type: ignore[arg-type]
            query="pipelines",
            output_format="structured",
            ctx=ctx,
        )

        payload = json.loads(out)
        assert "hints" in payload, "archive hint missing from structured payload"
        assert any("hidden in system namespaces" in h for h in payload["hints"])

    @pytest.mark.asyncio
    async def test_structured_surfaces_dim_mismatch_hint_once(self, bm25_only_components):
        """The dim-mismatch hint must surface on the first structured call
        and stay quiet on subsequent ones — same one-shot semantics
        ``mem_search`` uses via ``_announce_dim_mismatch_once``. Pin the
        AppContext announce flag explicitly and re-issue the search to
        catch a regression where the gate stops sticking.
        """
        import json

        comp, _ = bm25_only_components
        # Install a dim/model mismatch on the storage backend; the
        # ``embedding_mismatch`` property derives from these two attrs
        # (``_install_mismatch`` in test_trust_ux uses the same shape).
        comp.storage._dim_mismatch = (384, 1024)
        comp.storage._model_mismatch = ("onnx", "bge-small-en-v1.5", "onnx", "bge-m3")

        app = AppContext.from_components(comp)
        assert app._dim_mismatch_announced is False  # fresh AppContext default
        ctx = StubCtx(app)

        chunk = make_chunk(
            "alpha probe",
            namespace=f"{AGENT_NAMESPACE_PREFIX}alpha",
        )
        await comp.storage.upsert_chunks([chunk])

        first = await mem_agent_search(  # type: ignore[arg-type]
            query="probe",
            agent_id="alpha",
            output_format="structured",
            ctx=ctx,
        )
        second = await mem_agent_search(  # type: ignore[arg-type]
            query="probe",
            agent_id="alpha",
            output_format="structured",
            ctx=ctx,
        )

        first_hints = json.loads(first).get("hints", [])
        second_hints = json.loads(second).get("hints", [])
        assert any("embedding-reset" in h for h in first_hints), (
            "dim-mismatch hint missing from first structured call"
        )
        assert not any("embedding-reset" in h for h in second_hints), (
            "dim-mismatch hint repeated on second call — one-shot gate failed"
        )
        assert app._dim_mismatch_announced is True

    @pytest.mark.asyncio
    async def test_archive_hint_byte_identical_to_mem_search(self, bm25_only_components):
        """Pin: when both tools hit the un-pinned-archive path, the
        archive-filter hint they emit must be byte-identical so structured
        consumers parsing ``payload["hints"]`` can dedup by string identity
        across siblings. Punctuation drift (``"include them"`` vs
        ``"include them."``) breaks the aggregation contract.

        Scope note — the rule applies to the ``"search results"`` family
        (``mem_search`` / ``mem_agent_search``). ``mem_recall`` lives in a
        separate ``"memories recalled"`` family and intentionally uses
        ``X memory/memories`` rather than ``X result(s)``; that carveout
        is documented in ``feedback_hint_prose_parity_siblings.md``.
        """
        import json

        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        archived = make_chunk(
            "archived note about pipelines",
            namespace="archive:old",
        )
        await comp.storage.upsert_chunks([archived])

        search_out = await mem_search(  # type: ignore[arg-type]
            query="pipelines",
            output_format="structured",
            ctx=ctx,
        )
        agent_out = await mem_agent_search(  # type: ignore[arg-type]
            query="pipelines",
            output_format="structured",
            ctx=ctx,
        )

        search_hints = [
            h
            for h in (json.loads(search_out).get("hints") or [])
            if "hidden in system namespaces" in h
        ]
        agent_hints = [
            h
            for h in (json.loads(agent_out).get("hints") or [])
            if "hidden in system namespaces" in h
        ]

        assert search_hints and agent_hints, (
            "archive hint missing from one of the tools — fixture mis-setup "
            "or system_namespace_prefixes regression?"
        )
        assert search_hints[0] == agent_hints[0], (
            f"archive hint prose drift between siblings:\n"
            f"  mem_search:        {search_hints[0]!r}\n"
            f"  mem_agent_search:  {agent_hints[0]!r}\n"
            f"See feedback_hint_prose_parity_siblings.md"
        )


# ── Case G — per-project shared bucket (ADR-0028) ───────────────────────


class TestCaseGPerProjectSharedBucket:
    """End-to-end: ``mem_agent_search(shared_namespace="shared:projA")``
    merges a per-project shared bucket instead of the global ``shared``
    (ADR-0028). Two projects' teams that each pool into their own
    ``shared:<project>`` bucket therefore do not see each other, while the
    default (no ``shared_namespace``) keeps merging the single global
    ``shared`` exactly as before.
    """

    @pytest.mark.asyncio
    async def test_shared_namespace_scopes_merge_to_project_bucket(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="projA-planner", ctx=ctx)  # type: ignore[arg-type]

        # Same topic in both buckets, so BM25 alone would surface both;
        # only the namespace filter separates global from project-scoped.
        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "global shared note about rate limiting",
                    namespace=SHARED_NAMESPACE,
                ),
                make_chunk(
                    "project A shared note about rate limiting",
                    namespace="shared:projA",
                ),
            ]
        )

        # shared_namespace pinned to the project bucket → only project A's
        # note surfaces; the global one is excluded.
        out = await mem_agent_search(  # type: ignore[arg-type]
            query="rate limiting",
            agent_id="projA-planner",
            include_shared=True,
            shared_namespace="shared:projA",
            ctx=ctx,
        )
        assert "project A shared note" in out
        assert "global shared note" not in out

        # Default (no shared_namespace) merges the global bucket only —
        # unchanged from pre-ADR-0028 behaviour.
        out_global = await mem_agent_search(  # type: ignore[arg-type]
            query="rate limiting",
            agent_id="projA-planner",
            include_shared=True,
            ctx=ctx,
        )
        assert "global shared note" in out_global
        assert "project A shared note" not in out_global

    @pytest.mark.asyncio
    async def test_shared_namespace_ignored_when_include_shared_false(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        await mem_agent_register(agent_id="projA-planner", ctx=ctx)  # type: ignore[arg-type]
        await comp.storage.upsert_chunks(
            [
                make_chunk(
                    "project A shared note about caching",
                    namespace="shared:projA",
                ),
            ]
        )

        # include_shared=False drops the shared leg regardless of
        # shared_namespace; the empty private namespace yields nothing.
        out = await mem_agent_search(  # type: ignore[arg-type]
            query="caching",
            agent_id="projA-planner",
            include_shared=False,
            shared_namespace="shared:projA",
            ctx=ctx,
        )
        assert "No results found" in out

    @pytest.mark.asyncio
    async def test_hostile_shared_namespace_rejected(self, bm25_only_components):
        comp, _ = bm25_only_components
        app = AppContext.from_components(comp)
        ctx = StubCtx(app)

        # The arity-bypass shape that mem_session_start / mem_agent_share
        # reject (issue #496) must be rejected on this surface too.
        out = await mem_agent_search(  # type: ignore[arg-type]
            query="anything",
            agent_id="projA-planner",
            shared_namespace="agent-runtime:foo:bar",
            ctx=ctx,
        )
        assert "invalid namespace" in out


# ── Case H — CLI parity: mm add inherits the CLI session's agent ──────


class TestCaseHCliSessionWriteRouting:
    """The CLI mirror of Case E (#1991).

    ``mm session start --agent-id planner`` announced
    ``Namespace: agent-runtime:planner`` while the following ``mm add``
    wrote to ``default``, where a plain ``mm search`` returned it — the
    announced isolation did not exist. This drives the issue's exact
    four-command sequence through the real CLI code paths (``_start`` →
    ``_add`` → the search pipeline) against real storage.

    Unlike the MCP path there is no in-process binding to inherit: each
    ``mm`` invocation re-reads ``~/.memtomem/.current_session``, so HOME
    isolation is part of the contract under test.
    """

    @pytest.fixture
    def cli_env(self, bm25_only_components, monkeypatch, tmp_path):
        from contextlib import asynccontextmanager

        from helpers import set_home

        comp, _mem_dir = bm25_only_components
        set_home(monkeypatch, tmp_path / "cli-home")

        @asynccontextmanager
        async def fake_components():
            yield comp

        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
        monkeypatch.setattr(
            "memtomem.runtime.project_context._resolve_project_context_root", lambda comp: None
        )
        return comp

    @pytest.mark.asyncio
    async def test_cli_add_lands_in_the_announced_namespace(self, cli_env):
        from memtomem.cli.memory import _add
        from memtomem.cli.session_cmd import _start

        comp = cli_env
        session_id, _resumed, _ended = await _start("planner", None, None)
        row = await comp.storage.get_session(session_id)
        assert row["namespace"] == "agent-runtime:planner"  # what `start` echoes

        await _add("planner private note: roadmap draft v2", None, [], None)

        # A plain `mm search` hides system namespaces — the note is not here.
        hidden, _stats = await comp.search_pipeline.search("roadmap draft", top_k=10)
        assert hidden == []

        # …and the announced namespace is where it actually went.
        found, _stats = await comp.search_pipeline.search(
            "roadmap draft", top_k=10, namespace="agent-runtime:planner"
        )
        assert any("roadmap draft" in r.chunk.content for r in found)

    @pytest.mark.asyncio
    async def test_cli_add_without_session_stays_searchable(self, cli_env):
        # The no-session path must not change: writes stay in the default
        # namespace and a plain `mm search` finds them.
        from memtomem.cli.memory import _add

        comp = cli_env
        await _add("unbound note: quarterly planning offsite", None, [], None)

        found, _stats = await comp.search_pipeline.search("quarterly planning", top_k=10)
        assert any("quarterly planning" in r.chunk.content for r in found)


@pytest.fixture
async def dense_enabled_components(tmp_path, monkeypatch):
    """``bm25_only_components`` with dense retrieval switched on.

    ``dense_suppressed_mismatch`` only sets when ``enable_dense`` is true, and
    a mismatched store never reaches the embedder (the pipeline drops the leg
    first), so the default ``none`` provider suffices — no model download.
    """
    from memtomem.config import Mem2MemConfig
    from memtomem.server.component_factory import close_components, create_components

    mem_dir = tmp_path / "memories"
    mem_dir.mkdir(exist_ok=True)

    isolate_memtomem_env(monkeypatch)

    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "dense.db"
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.dimension = 1024
    config.search.enable_dense = True

    comp = await create_components(config)
    try:
        yield comp, mem_dir
    finally:
        await close_components(comp)


class TestAgentSearchDenseSuppression:
    """#2063: mem_agent_search must report a dropped dense leg like mem_search.

    The sibling tool routes through the same ``run_search`` and carries the
    same one-shot gate, so the pair is audited together (the two have drifted
    apart before — #2085).
    """

    @pytest.mark.asyncio
    async def test_structured_repeats_the_hint_and_drops_the_long_form(
        self, dense_enabled_components
    ):
        import json

        comp, _ = dense_enabled_components
        comp.storage._dim_mismatch = (384, 1024)
        comp.storage._model_mismatch = ("onnx", "bge-small-en-v1.5", "onnx", "bge-m3")

        app = AppContext.from_components(comp)
        ctx = StubCtx(app)
        await comp.storage.upsert_chunks(
            [make_chunk("alpha probe", namespace=f"{AGENT_NAMESPACE_PREFIX}alpha")]
        )

        for _ in range(2):
            payload = json.loads(
                await mem_agent_search(  # type: ignore[arg-type]
                    query="probe",
                    agent_id="alpha",
                    output_format="structured",
                    ctx=ctx,
                )
            )
            hints = payload.get("hints") or []
            assert any("dense retrieval did not contribute" in h for h in hints)
            assert any("DB stored onnx/bge-small-en-v1.5 (384d)" in h for h in hints)
            # Same dims, same fix — the long-form would only repeat itself.
            assert not any("Note: embedding dimension mismatch" in h for h in hints)

        # Unconsumed, so mem_add / mem_recall still owe the operator one.
        assert app._dim_mismatch_announced is False

    @pytest.mark.asyncio
    async def test_compact_text_carries_the_hint_on_every_call(self, dense_enabled_components):
        comp, _ = dense_enabled_components
        comp.storage._dim_mismatch = (384, 1024)

        app = AppContext.from_components(comp)
        ctx = StubCtx(app)
        await comp.storage.upsert_chunks(
            [make_chunk("alpha probe", namespace=f"{AGENT_NAMESPACE_PREFIX}alpha")]
        )

        first = await mem_agent_search(query="probe", agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]
        second = await mem_agent_search(query="probe", agent_id="alpha", ctx=ctx)  # type: ignore[arg-type]

        assert "dense retrieval did not contribute" in first
        assert "dense retrieval did not contribute" in second
