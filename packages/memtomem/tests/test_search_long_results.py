"""What mem_search and mem_agent_search show of a match that is too long to show whole.

The cut text has to lead somewhere: the id it names must be one that mem_read resolves for this
caller, and a match from another project, whose id does not resolve (ADR-0036), must name another way.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from helpers import StubCtx, make_chunk
from memtomem.constants import AGENT_NAMESPACE_PREFIX
from memtomem.server.context import AppContext
from memtomem.server.formatters import _format_results
from memtomem.server.tools.browse import mem_read
from memtomem.server.tools.multi_agent import mem_agent_search
from memtomem.server.tools.search import mem_search

LONG = "lengthy probe " + "x" * 1986 + "THE END"
READ_HINT = re.compile(r"\[7 more characters: mem_read chunk_id=([0-9a-f-]{36})\]")


def _result(content: str, rank: int = 1, window: str | None = None):
    chunk = make_chunk(content)
    context = None
    if window is not None:
        near = [SimpleNamespace(content=window)]
        context = SimpleNamespace(
            window_before=near, window_after=near, chunk_position=2, total_chunks_in_file=3
        )
    return SimpleNamespace(chunk=chunk, score=0.9, rank=rank, context=context)


@pytest.fixture
async def app(bm25_only_components):
    comp, _ = bm25_only_components
    return AppContext.from_components(comp)


@pytest.mark.parametrize("output_format", ["compact", "verbose"])
@pytest.mark.parametrize("tool", ["mem_search", "mem_agent_search"])
async def test_a_cut_match_names_an_id_that_mem_read_resolves(app, tool, output_format):
    ctx = StubCtx(app)
    agent = tool == "mem_agent_search"
    namespace = f"{AGENT_NAMESPACE_PREFIX}alpha" if agent else "default"
    await app.storage.upsert_chunks([make_chunk(LONG, namespace=namespace)])
    if agent:
        out = await mem_agent_search(
            query="lengthy probe", agent_id="alpha", output_format=output_format, ctx=ctx
        )
    else:
        out = await mem_search(query="lengthy probe", output_format=output_format, ctx=ctx)
    assert LONG[:2000] + "..." in out
    assert "THE END" not in out
    assert "THE END" in await mem_read(chunk_id=READ_HINT.search(out)[1], ctx=ctx)


@pytest.mark.parametrize("output_format", ["compact", "verbose"])
async def test_a_cut_match_of_another_project_names_a_way_that_works(app, output_format, tmp_path):
    ctx = StubCtx(app)
    chunk = make_chunk(LONG)
    elsewhere = {"scope": "project_shared", "project_root": tmp_path / "elsewhere"}
    chunk = replace(chunk, metadata=replace(chunk.metadata, **elsewhere))
    await app.storage.upsert_chunks([chunk])
    ask = {"query": "lengthy probe", "scope": "project_shared", "ctx": ctx}
    out = await mem_search(output_format=output_format, **ask)
    assert '[7 more characters: repeat this search with output_format="structured"]' in out
    assert "mem_read" not in out
    # Both halves of the reason: the id does not resolve here, and the way named does work.
    assert "not found" in await mem_read(chunk_id=str(chunk.id), ctx=ctx)
    whole = json.loads(await mem_search(output_format="structured", **ask))
    assert whole["results"][0]["content"] == LONG


@pytest.mark.parametrize("tool", ["mem_search", "mem_agent_search"])
async def test_a_cut_match_of_the_callers_own_project_can_be_read(app, tool, tmp_path, monkeypatch):
    """The project tier alone must not send the reader the other way, and the root is found once."""
    ctx = StubCtx(app)
    calls = []

    def root(_app, **_scope):
        calls.append(1)
        return tmp_path

    monkeypatch.setattr("memtomem.server.tools.search._resolve_project_context_root", root)
    namespace = f"{AGENT_NAMESPACE_PREFIX}alpha" if tool == "mem_agent_search" else "default"
    chunk = make_chunk(LONG, namespace=namespace)
    here = {"scope": "project_shared", "project_root": tmp_path}
    await app.storage.upsert_chunks([replace(chunk, metadata=replace(chunk.metadata, **here))])
    if tool == "mem_agent_search":
        out = await mem_agent_search(query="lengthy probe", agent_id="alpha", ctx=ctx)
    else:
        out = await mem_search(query="lengthy probe", ctx=ctx)
    assert len(calls) == 1
    assert "THE END" in await mem_read(chunk_id=READ_HINT.search(out)[1], ctx=ctx)


@pytest.mark.parametrize("verbose", [False, True])
@pytest.mark.parametrize("window", [None, "n" * 210])
def test_the_cut_is_at_2000_and_neighbours_stay_at_200(verbose, window):
    out = _format_results([_result("x" * 2000 + "yyy", window=window)], verbose=verbose)
    assert re.search(r"(?<!x)x{2000}\.\.\.", out)
    assert "y" not in out.partition("[3 more characters")[0]
    whole = _format_results([_result("x" * 2000, window=window)], verbose=verbose)
    assert re.search(r"(?<!x)x{2000}(?![x.])", whole)
    assert "more characters" not in whole
    assert [len(run) for run in re.findall("n{100,}", out)] == ([200, 200] if window else [])


@pytest.mark.parametrize("window", [None, "near", "a\n```python\ncode"])
@pytest.mark.parametrize(
    "content",
    [
        "a\n```py\nx = 1\n```\nb",
        "p" * 600 + "\n```\nx = 1\n```\nb",
        "a\n````md\n```\nx\n```\n````\nb",
        "a\n```py\n" + "x" * 2500,
    ],
    ids=["closed", "closed-after-500", "nested", "cut-open"],
)
def test_a_fence_in_a_match_does_not_swallow_the_next_result(content, window):
    out = _format_results([_result(content, window=window), _result("second", 2)], verbose=True)
    fence, outside, inside = "", [], []
    for line in out.splitlines():
        ticks = re.match("`*", line)[0]
        if fence:
            # CommonMark: only a bare run at least as long as the opening one closes the block.
            if line == ticks and len(ticks) >= len(fence):
                fence = ""
            else:
                inside.append(line)
        elif len(ticks) >= 3:
            fence = ticks
        else:
            outside.append(line)
    assert fence == ""
    assert any(line.startswith("**[2]**") for line in outside)
    assert set(content[:2000].splitlines()) <= {line.removesuffix("...") for line in inside}
    hints = [line for line in outside if "more characters" in line]
    assert len(hints) == (len(content) > 2000)
