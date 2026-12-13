"""#3982: writers under user-base subdirectories judge where their targets resolve.

``mem_fetch`` (``<base>/_fetched/``), the Notion/Obsidian importers
(``<base>/_imported/<source>/``), and the session-summary archive
(``<base>/sessions/<YYYY-MM>/``) previously checked only leaf symlinks via
``refuse_replace_target`` and classified scope on the spelled path. A symlinked
subdirectory pointing into a registered ``project_shared`` tier bypassed
Gate B and ``force_unsafe`` hard-refusal and wrote directly into the shared
tier.
"""

from __future__ import annotations

import logging
import os
import socket
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools import importers as importer_tools
from memtomem.server.tools import url_index as url_tools
from memtomem.server.tools.session import (
    _guard_and_prepare_summary,
    mem_session_end,
    mem_session_start,
)

_REFUSAL = "nothing was written"
_SECRET = "hf" + "_FAKEfake0123456789FAKEfake01234567"


def _symlink_dir_or_skip(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")


def _shared_tier(comp, mem_dir: Path, tmp_path: Path, where: str) -> Path:
    root = {"outside": tmp_path / "proj", "nested": mem_dir / "proj"}[where]
    tier = root / ".memtomem" / "memories"
    tier.mkdir(parents=True, exist_ok=True)
    comp.config.indexing.project_memory_dirs = [tier]
    return tier


def _mock_fetch_network(monkeypatch) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="# Fetched\n\nBody written through internal user-tier link.\n",
            headers={"content-type": "text/plain"},
        )

    real_client = httpx.AsyncClient

    class _MockAsyncClient(real_client):
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _MockAsyncClient)


def _write_source_tree(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


# ── mem_fetch (<base>/_fetched/) ───────────────────────────────────────────


@pytest.mark.parametrize("where", ["outside", "nested"])
async def test_mem_fetch_refuses_fetched_dir_linked_into_shared_tier(
    bm25_only_components, tmp_path, where
):
    comp, mem_dir = bm25_only_components
    tier = _shared_tier(comp, mem_dir, tmp_path, where)
    _symlink_dir_or_skip(mem_dir / "_fetched", tier)
    ctx = StubCtx(AppContext.from_components(comp))

    out = await url_tools.mem_fetch("https://example.com/page", force_unsafe=True, ctx=ctx)

    assert out.startswith("Error:") and _REFUSAL in out, out
    assert list(tier.iterdir()) == []
    assert (await comp.storage.get_stats())["total_chunks"] == 0


async def test_mem_fetch_allows_fetched_dir_linked_inside_user_tier(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    real = mem_dir / "elsewhere"
    real.mkdir()
    _symlink_dir_or_skip(mem_dir / "_fetched", real)
    _mock_fetch_network(monkeypatch)
    ctx = StubCtx(AppContext.from_components(comp))

    out = await url_tools.mem_fetch("https://example.com/page", ctx=ctx)

    assert not out.startswith("Error:"), out
    written = list(real.glob("*.md"))
    assert len(written) == 1
    assert "Body written through internal user-tier link." in written[0].read_text(encoding="utf-8")


# ── importers (<base>/_imported/<source>/) ─────────────────────────────────


@pytest.mark.parametrize("where", ["outside", "nested"])
@pytest.mark.parametrize("kind", ["notion", "obsidian"])
@pytest.mark.parametrize("link_level", ["_imported", "source_dir"])
async def test_importers_refuse_output_dir_linked_into_shared_tier(
    bm25_only_components, tmp_path, where, kind, link_level
):
    comp, mem_dir = bm25_only_components
    tier = _shared_tier(comp, mem_dir, tmp_path, where)
    link_path = mem_dir / "_imported" if link_level == "_imported" else mem_dir / "_imported" / kind
    _symlink_dir_or_skip(link_path, tier)
    source = _write_source_tree(tmp_path / "src", {"note.md": f"# Secret\n\n{_SECRET}\n"})
    ctx = StubCtx(AppContext.from_components(comp))
    tool = getattr(importer_tools, f"mem_import_{kind}")

    out = await tool(str(source), force_unsafe=True, ctx=ctx)

    assert out.startswith("Error:") and _REFUSAL in out, out
    assert list(tier.iterdir()) == []
    assert (await comp.storage.get_stats())["total_chunks"] == 0


@pytest.mark.parametrize("where", ["outside", "nested"])
@pytest.mark.parametrize("kind", ["notion", "obsidian"])
async def test_importers_skip_nested_subdir_linked_into_shared_tier(
    bm25_only_components, tmp_path, where, kind
):
    comp, mem_dir = bm25_only_components
    tier = _shared_tier(comp, mem_dir, tmp_path, where)
    out_dir = mem_dir / "_imported" / kind
    _symlink_dir_or_skip(out_dir / "sub", tier)
    source = _write_source_tree(
        tmp_path / "src",
        {
            "safe.md": "# Safe\n\nzqsafe top-level note\n",
            "sub/leak.md": f"# Secret\n\n{_SECRET}\n",
        },
    )
    ctx = StubCtx(AppContext.from_components(comp))
    tool = getattr(importer_tools, f"mem_import_{kind}")

    out = await tool(str(source), force_unsafe=True, ctx=ctx)

    assert "- Files imported: 1" in out.splitlines(), out
    assert "- Skipped (target is a symlink): 1" in out.splitlines(), out
    assert list(tier.iterdir()) == []
    assert (out_dir / "safe.md").is_file()


@pytest.mark.parametrize("kind", ["notion", "obsidian"])
async def test_importers_allow_dir_linked_inside_user_tier(bm25_only_components, tmp_path, kind):
    comp, mem_dir = bm25_only_components
    real = mem_dir / "elsewhere"
    real.mkdir()
    _symlink_dir_or_skip(mem_dir / "_imported" / kind, real)
    source = _write_source_tree(tmp_path / "src", {"note.md": "# Note\n\nimported safely\n"})
    ctx = StubCtx(AppContext.from_components(comp))
    tool = getattr(importer_tools, f"mem_import_{kind}")

    out = await tool(str(source), ctx=ctx)

    assert "- Files imported: 1" in out.splitlines(), out
    assert (real / "note.md").is_file()


# ── session summary archive (<base>/sessions/<YYYY-MM>/) ───────────────────


@pytest.mark.parametrize("where", ["outside", "nested"])
@pytest.mark.parametrize("link_level", ["sessions", "month"])
async def test_session_end_declines_archive_linked_into_shared_tier(
    bm25_only_components, tmp_path, caplog, where, link_level
):
    comp, mem_dir = bm25_only_components
    tier = _shared_tier(comp, mem_dir, tmp_path, where)
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    link_path = mem_dir / "sessions" if link_level == "sessions" else mem_dir / "sessions" / month
    _symlink_dir_or_skip(link_path, tier)
    app = AppContext.from_components(comp)
    ctx = StubCtx(app)

    await mem_session_start(agent_id="tester", ctx=ctx)
    session_id = app.current_session_id
    assert session_id is not None

    with caplog.at_level(logging.WARNING, logger="memtomem.server.tools.session"):
        out = await mem_session_end(
            summary="an ordinary summary with no secrets",
            force_unsafe=True,
            ctx=ctx,
        )

    assert "Session ended" in out
    row = await comp.storage.get_session(session_id)
    assert row["summary"] == "an ordinary summary with no secrets"
    assert list(tier.iterdir()) == []
    assert any("session_summary_archive_declined" in r.message for r in caplog.records)


def test_session_summary_guard_declines_linked_archive_even_with_force_unsafe(
    bm25_only_components, tmp_path
):
    comp, mem_dir = bm25_only_components
    tier = _shared_tier(comp, mem_dir, tmp_path, "outside")
    _symlink_dir_or_skip(mem_dir / "sessions", tier)
    app = AppContext.from_components(comp)

    blocked, prepared = _guard_and_prepare_summary(
        app,
        session_id="linkedarchive",
        agent_id="tester",
        summary=f"secret: {_SECRET}",
        event_counts={"note": 1},
        force_unsafe=True,
    )

    assert blocked is False
    assert prepared is None
    assert list(tier.iterdir()) == []


async def test_session_end_still_archives_when_sessions_linked_inside_user_tier(
    bm25_only_components,
):
    comp, mem_dir = bm25_only_components
    real = mem_dir / "elsewhere"
    real.mkdir()
    _symlink_dir_or_skip(mem_dir / "sessions", real)
    app = AppContext.from_components(comp)
    ctx = StubCtx(app)

    await mem_session_start(agent_id="tester", ctx=ctx)
    session_id = app.current_session_id
    assert session_id is not None

    out = await mem_session_end(summary="archived inside user tier", ctx=ctx)

    assert "Session ended" in out
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    assert (real / month / f"{session_id}.md").is_file()
