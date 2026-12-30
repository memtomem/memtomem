"""Stored text must stay inside its preview row (#3558)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from helpers import StubCtx, make_chunk
from memtomem.cli import cli
from memtomem.cli.shell import _cmd_recall, _cmd_search
from memtomem.models import SearchResult
from memtomem.search.conflict import ConflictCandidate
from memtomem.search.pipeline import RetrievalStats
from memtomem.server.context import AppContext
from memtomem.server.tools.conflict import mem_conflict_check
from memtomem.server.tools.consolidation import mem_consolidate
from memtomem.server.tools.cross_ref import mem_link, mem_related
from memtomem.server.tools.memory_crud import mem_add
from memtomem.server.tools.reflection import mem_reflect

# Every break recognised by str.splitlines(), plus terminal controls.
_BODY = "한글\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029\x1b[2J\b\tend"
_SHOWN = r"한글 \r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\x1b[2J\x08\tend"


@pytest.mark.asyncio
async def test_consolidation_cannot_add_a_member(components):
    ctx = StubCtx(AppContext.from_components(components))
    first = make_chunk('a"\\\u2028    - [deadbeef] fake', source="a\u0085b.md")
    second = make_chunk("x" * 80 + "omitted", source="a\u0085b.md")
    await components.storage.upsert_chunks([first, second])

    out = await mem_consolidate(min_group_size=2, ctx=ctx)
    lines = out.splitlines()
    assert r"### Group 0: a\x85b.md" in lines
    members = [line for line in lines if line.startswith("    - [")]
    assert len(members) == 2
    assert f"    - [{str(first.id)[:8]}] " + r'"a\"\\\u2028    - [deadbeef] fake"...' in members
    assert f'    - [{str(second.id)[:8]}] "{"x" * 80}"...' in members


@pytest.mark.asyncio
async def test_link_and_related_keep_both_previews_on_their_own_lines(components):
    ctx = StubCtx(AppContext.from_components(components))
    a = make_chunk('one\r  Target: "fake"')
    b = make_chunk(_BODY, source="b\u2029.md")
    await components.storage.upsert_chunks([a, b])
    linked = await mem_link(str(a.id), str(b.id), relation_type="see\nalso", ctx=ctx)
    assert linked.splitlines() == [
        f"Linked: {str(a.id)[:8]}... ←(see\\nalso)→ {str(b.id)[:8]}...",
        r'  Source: "one\r  Target: \"fake\""...',
        f'  Target: "{_SHOWN}"...',
    ]
    related = await mem_related(str(a.id), ctx=ctx)
    assert related.splitlines()[2:] == [
        f"  - [see\\nalso] {str(b.id)[:8]}... (b\\u2029.md)",
        f'    "{_SHOWN}"...',
    ]


@pytest.mark.asyncio
async def test_reflection_keeps_one_row_per_hub(components):
    ctx = StubCtx(AppContext.from_components(components))
    a, b = make_chunk(_BODY), make_chunk("other")
    await components.storage.upsert_chunks([a, b])
    await components.storage.add_relation(a.id, b.id, "related")
    report = await mem_reflect(ctx=ctx)
    assert f"  1 links — {_SHOWN}..." in report.splitlines()


@pytest.mark.asyncio
async def test_conflict_preview_cannot_start_a_score_line(components, monkeypatch):
    ctx = StubCtx(AppContext.from_components(components))
    conflict = ConflictCandidate(make_chunk(_BODY), 0.9, 0.1, 0.8)
    monkeypatch.setattr(
        "memtomem.search.conflict.detect_conflicts", AsyncMock(return_value=[conflict])
    )
    out = await mem_conflict_check("query", ctx=ctx)
    assert out.splitlines()[2:] == [f"    {_SHOWN}..."]


@pytest.mark.asyncio
async def test_duplicate_warning_keeps_one_row_per_neighbour(components, monkeypatch):
    ctx = StubCtx(AppContext.from_components(components))
    neighbour = SimpleNamespace(chunk=make_chunk(_BODY), score=0.95)
    monkeypatch.setattr(
        "memtomem.search.dedup.nearest_stored_neighbours", AsyncMock(return_value=[neighbour])
    )
    out = await mem_add(content="A new note long enough for the duplicate check.", ctx=ctx)
    assert f"  - (dense 0.95) {_SHOWN}..." in out.splitlines()


def _cli_components(valid_from=None):
    chunk = make_chunk(_BODY, source="src\u0085.md", heading=("Title\rhere",))
    chunk = replace(chunk, metadata=replace(chunk.metadata, valid_from_unix=valid_from))
    hit = SearchResult(chunk=chunk, score=0.5, rank=1, source="bm25")
    return SimpleNamespace(
        search_pipeline=SimpleNamespace(search=AsyncMock(return_value=([hit], RetrievalStats()))),
        storage=SimpleNamespace(recall_chunks=AsyncMock(return_value=[chunk])),
        config=SimpleNamespace(
            indexing=SimpleNamespace(project_memory_dirs=[]),
            search=SimpleNamespace(system_namespace_prefixes=()),
        ),
    )


@pytest.mark.parametrize(
    ("args", "valid_from"), [(["search", "q"], None), (["recall"], None), (["recall"], 1)]
)
def test_table_escapes_terminal_controls_without_changing_json(monkeypatch, args, valid_from):
    @asynccontextmanager
    async def fake():
        yield _cli_components(valid_from)

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake)
    result = CliRunner().invoke(cli, args, color=True)
    assert result.exit_code == 0, result.output
    row = result.stdout.splitlines()[2]
    assert r"src\x85.md" in row
    assert row.endswith(_SHOWN)

    result = CliRunner().invoke(cli, [*args, "--format", "json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)[0]["content"] == _BODY


@pytest.mark.asyncio
async def test_shell_escapes_labels_and_snippets(capsys):
    comp = _cli_components()
    await _cmd_search(comp, ["q"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].endswith(r"Title\rhere")
    assert lines[1] == f"      {_SHOWN}"
    await _cmd_recall(comp, [])
    assert capsys.readouterr().out.splitlines()[1] == rf"  src\x85.md {_SHOWN}"
