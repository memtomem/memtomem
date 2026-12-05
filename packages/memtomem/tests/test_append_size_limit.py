"""An append that would leave its source past the index size limit writes nothing (#3916).

The re-index skips a source larger than ``_MAX_INDEX_FILE_BYTES`` and reports
it only in its stats, so an entry appended to such a file was on disk and not
searchable, and so was every entry after it. #3915 made the chunk rewrites
refuse that; the appends now refuse it too: a target already past the limit,
or one this append would take past it, is refused with nothing written.

The append's own open decides (``memory_writer.append_blocks``), since the
file can grow between the preflight read and the write. ``mem_add`` and
``mem_batch_add`` also refuse a target the preflight already saw past the
limit before they take an idempotency claim, whose release is best-effort.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock

import pytest

from helpers import StubCtx
from memtomem import privacy
from memtomem.indexing import engine
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD
from memtomem.source_provenance import (
    AppendTooLargeError,
    append_source_too_large_detail,
    append_too_large_detail,
)
from memtomem.tools import memory_writer
from memtomem.tools.memory_writer import append_blocks, read_for_append
from test_append_judged_source import _CLEAN_A, _SECRET, _holds
from test_excluded_target_writes import (
    _append,
    _patch_cli_components,
    _snapshot,
    _web_client,
    click_unstyle,
)

_NT = os.name == "nt"


@pytest.fixture(autouse=True)
def _reset_counters():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


@pytest.fixture
async def day_file(bm25_only_components):
    """Today's day file, indexed: the file every appender writes by default."""
    from datetime import datetime, timezone

    comp, mem_dir = bm25_only_components
    source = mem_dir / f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.md"
    source.write_text(_CLEAN_A, encoding="utf-8")
    assert (await comp.index_engine.index_file(source, ingress_guarded=True)).indexed_chunks == 1
    return comp, mem_dir, source


def _limit(monkeypatch, limit: int) -> int:
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", limit)
    return limit


def _ledger(comp) -> list:
    return comp.storage._get_db().execute("SELECT tool, key FROM idempotency_ledger").fetchall()


def _quiet(monkeypatch, comp) -> tuple[AsyncMock, list[int]]:
    """Spies proving a refusal re-indexed nothing and dropped no warmed query."""
    index = AsyncMock(wraps=comp.index_engine.index_file)
    monkeypatch.setattr(comp.index_engine, "index_file", index)
    invalidated: list[int] = []
    real = comp.search_pipeline.invalidate_cache

    def invalidate(*args, **kwargs):
        invalidated.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate)
    return index, invalidated


# ── the texts ────────────────────────────────────────────────────────────


def test_the_refusal_texts():
    assert append_source_too_large_detail(10 * 1024 * 1024) == (
        "source_too_large: the source file is larger than the indexer reads (max 10 MB), so an "
        "entry appended to it would not be searchable; nothing was written. Split the file and "
        "reindex the parts, then add the entry again."
    )
    assert append_too_large_detail(10 * 1024 * 1024) == (
        "source_too_large: this entry would make the source file larger than the indexer reads "
        "(max 10 MB), so it would not be searchable; nothing was written. Split the file and "
        "reindex the parts first, or add a shorter entry."
    )


# ── the writer ───────────────────────────────────────────────────────────


def test_an_append_to_a_source_grown_past_the_limit_after_its_read_writes_nothing(
    tmp_path, monkeypatch
):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 60)
    limit = _limit(monkeypatch, 64)
    judged = read_for_append(source)
    with open(source, "ab") as fh:  # another writer; the inode is kept
        fh.write(b"y" * 10)

    with pytest.raises(AppendTooLargeError) as refused:
        append_blocks(source, ["new"], judged=judged)

    assert str(refused.value) == append_source_too_large_detail(limit)
    assert source.read_bytes() == b"x" * 60 + b"y" * 10


def test_an_append_that_would_cross_the_limit_writes_nothing(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 60)
    limit = _limit(monkeypatch, 64)

    with pytest.raises(AppendTooLargeError) as refused:
        append_blocks(source, ["abcde"], judged=read_for_append(source))

    assert str(refused.value) == append_too_large_detail(limit)
    assert source.read_bytes() == b"x" * 60


def test_an_append_that_lands_exactly_on_the_limit_is_written(tmp_path, monkeypatch):
    """The indexer skips only a file larger than the limit."""
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 60)
    _limit(monkeypatch, 64)

    append_blocks(source, ["abcd"], judged=read_for_append(source))

    assert source.read_bytes() == b"x" * 60 + b"abcd"


@pytest.mark.parametrize(("text", "written"), [("éé", True), ("ééé", False)])
def test_the_size_is_counted_in_utf8_bytes(tmp_path, monkeypatch, text, written):
    """Three characters fit in 64 - 60 as characters; their six bytes do not."""
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 60)
    limit = _limit(monkeypatch, 64)
    judged = read_for_append(source)

    if written:
        append_blocks(source, [text], judged=judged)
        assert source.read_bytes() == b"x" * 60 + text.encode("utf-8")
    else:
        with pytest.raises(AppendTooLargeError) as refused:
            append_blocks(source, [text], judged=judged)
        assert str(refused.value) == append_too_large_detail(limit)
        assert source.read_bytes() == b"x" * 60


def test_a_new_file_too_large_for_one_append_is_not_created(tmp_path, monkeypatch):
    source = tmp_path / "new.md"
    limit = _limit(monkeypatch, 64)
    judged = read_for_append(source)
    assert not judged.existed

    with pytest.raises(AppendTooLargeError) as refused:
        append_blocks(source, ["z" * 65], judged=judged)

    assert str(refused.value) == append_too_large_detail(limit)
    assert not source.exists()


def test_a_new_file_grown_by_another_writer_before_the_write_is_refused(tmp_path, monkeypatch):
    source = tmp_path / "new.md"
    limit = _limit(monkeypatch, 64)
    judged = read_for_append(source)
    real_create = memory_writer._create_judged

    def create_then_grow(path):
        handle = real_create(path)
        with open(path, "ab") as fh:
            fh.write(b"w" * 60)
        return handle

    monkeypatch.setattr(memory_writer, "_create_judged", create_then_grow)

    with pytest.raises(AppendTooLargeError) as refused:
        append_blocks(source, ["abcde"], judged=judged)

    assert str(refused.value) == append_too_large_detail(limit)
    assert source.read_bytes() == b"w" * 60


def test_an_empty_batch_against_a_source_past_the_limit_writes_nothing_and_is_not_refused(
    tmp_path, monkeypatch
):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 65)
    _limit(monkeypatch, 64)

    appended = append_blocks(source, [], judged=read_for_append(source))

    assert appended.text == ""
    assert source.read_bytes() == b"x" * 65


@pytest.mark.parametrize("existed", [True, False], ids=["existing", "fresh"])
def test_a_newline_counts_as_the_bytes_the_text_mode_write_puts_on_disk(
    tmp_path, monkeypatch, existed
):
    """``a\\nb\\n`` is four bytes, or six once Windows' text mode writes CRLF.

    The expected outcome is the platform's, so a writer that counted LF bytes
    on Windows fails the Windows job.
    """
    source = tmp_path / "a.md"
    if existed:
        source.write_bytes(b"x" * 60)
    base = 60 if existed else 0
    limit = _limit(monkeypatch, base + 4)
    judged = read_for_append(source)

    if _NT:
        with pytest.raises(AppendTooLargeError) as refused:
            append_blocks(source, ["a\nb\n"], judged=judged)
        assert str(refused.value) == append_too_large_detail(limit)
        if existed:
            assert source.read_bytes() == b"x" * 60
        else:
            assert not source.exists()
    else:
        append_blocks(source, ["a\nb\n"], judged=judged)
        assert source.read_bytes() == b"x" * base + b"a\nb\n"


# ── every appender ───────────────────────────────────────────────────────

# ``mm agent share`` writes each copy to a file of its own (tested below).
SURFACES = ("mcp_add", "mcp_batch_add", "cli_add", "shell_add", "web_add", "langgraph_add")


def _refusal(surface: str, result, detail: str) -> None:
    """Assert ``result`` is ``surface``'s refusal carrying exactly ``detail``."""
    if surface in ("mcp_add", "mcp_batch_add"):
        assert result == f"Error: {detail}", result
    elif surface == "cli_add":
        assert result == detail, result
    elif surface == "shell_add":
        assert click_unstyle(result) == f"{detail}\n", result
    elif surface == "web_add":
        assert result.status_code == 409, result.text
        assert result.json()["detail"] == detail, result.text
    elif surface == "langgraph_add":
        assert result == {"error": "index_blocked", "detail": f"Error: {detail}", "written": False}
    else:
        raise AssertionError(surface)


@pytest.mark.parametrize("surface", SURFACES)
async def test_every_appender_refuses_a_source_already_past_the_limit(
    day_file, monkeypatch, capsys, surface
):
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) - 1)
    index, invalidated = _quiet(monkeypatch, comp)

    result = await _append(surface, comp, monkeypatch, capsys, "")

    _refusal(surface, result, append_source_too_large_detail(limit))
    assert source.read_bytes() == before
    assert _ledger(comp) == []
    assert _holds(comp) == {}
    index.assert_not_called()
    assert invalidated == []


@pytest.mark.parametrize("surface", SURFACES)
async def test_every_appender_refuses_an_entry_that_would_cross_the_limit(
    day_file, monkeypatch, capsys, surface
):
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) + 5)
    index, invalidated = _quiet(monkeypatch, comp)

    result = await _append(surface, comp, monkeypatch, capsys, "")

    _refusal(surface, result, append_too_large_detail(limit))
    assert source.read_bytes() == before
    assert _ledger(comp) == [], "a refused append must leave its key re-runnable"
    assert _holds(comp) == {}
    index.assert_not_called()
    assert invalidated == []


# ── MCP: the claim ───────────────────────────────────────────────────────


def _spy_claim(monkeypatch, comp) -> AsyncMock:
    spy = AsyncMock(wraps=comp.storage.idempotency_claim)
    monkeypatch.setattr(comp.storage, "idempotency_claim", spy)
    return spy


async def _mcp(surface: str, comp, key: str) -> str:
    ctx = StubCtx(AppContext.from_components(comp))
    if surface == "mcp_add":
        return await memory_crud.mem_add("NEW ENTRY", idempotency_key=key, ctx=ctx)
    return await memory_crud.mem_batch_add(
        [{"content": ""}, {"content": "NEW ENTRY"}], idempotency_key=key, ctx=ctx
    )


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add"])
async def test_a_source_the_preflight_saw_past_the_limit_is_refused_before_the_claim(
    day_file, monkeypatch, surface
):
    comp, _mem_dir, source = day_file
    limit = _limit(monkeypatch, len(source.read_bytes()) - 1)
    claim = _spy_claim(monkeypatch, comp)

    result = await _mcp(surface, comp, "k-past")

    assert result == f"Error: {append_source_too_large_detail(limit)}"
    claim.assert_not_called()


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add"])
async def test_an_append_refused_at_its_open_releases_its_claim(day_file, monkeypatch, surface):
    """Crossing is only known to the write: the claim is taken, then released."""
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    _limit(monkeypatch, len(before) + 5)
    claim = _spy_claim(monkeypatch, comp)

    refused = await _mcp(surface, comp, "k-cross")

    assert refused == f"Error: {append_too_large_detail(len(before) + 5)}", refused
    claim.assert_awaited_once()
    assert _ledger(comp) == []
    assert _holds(comp) == {}
    assert source.read_bytes() == before

    _limit(monkeypatch, 10 * 1024 * 1024)
    retried = await _mcp(surface, comp, "k-cross")

    assert not retried.startswith("Error"), retried
    assert "NEW ENTRY" in source.read_text(encoding="utf-8")


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add"])
async def test_a_source_grown_past_the_limit_after_the_preflight_releases_the_claim(
    day_file, monkeypatch, surface
):
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) + 4096)
    grown = b"\n" * (limit + 1 - len(before))
    original = memory_writer.append_blocks

    def grow_then_append(file_path, blocks, *, judged):
        with open(file_path, "ab") as fh:
            fh.write(grown)
        return original(file_path, blocks, judged=judged)

    monkeypatch.setattr(memory_writer, "append_blocks", grow_then_append)
    claim = _spy_claim(monkeypatch, comp)

    result = await _mcp(surface, comp, "k-grown")

    assert result == f"Error: {append_source_too_large_detail(limit)}", result
    claim.assert_awaited_once()
    assert _ledger(comp) == []
    assert _holds(comp) == {}
    assert source.read_bytes() == before + grown

    # The other writer's bytes go and the limit stays: the same key now appends.
    monkeypatch.setattr(memory_writer, "append_blocks", original)
    source.write_bytes(before)
    retried = await _mcp(surface, comp, "k-grown")

    assert not retried.startswith("Error"), retried
    assert "NEW ENTRY" in source.read_text(encoding="utf-8")


@pytest.mark.parametrize("entries", [[], [{"content": ""}]], ids=["none", "all_empty"])
async def test_an_all_empty_batch_against_a_source_past_the_limit_is_not_refused(
    day_file, monkeypatch, entries
):
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    _limit(monkeypatch, len(before) - 1)
    ctx = StubCtx(AppContext.from_components(comp))

    result = await memory_crud.mem_batch_add(entries, ctx=ctx)

    assert not result.startswith("Error"), result
    assert source.read_bytes() == before


async def test_a_source_past_the_limit_holding_blocked_content_is_still_held(day_file, monkeypatch):
    """The privacy preflight still reads and judges the whole file before the size check.

    Its refusal holds the source's indexed chunks; a size refusal ahead of it
    would leave them searchable beside content that may not be indexed.
    """
    comp, _mem_dir, source = day_file
    with open(source, "a", encoding="utf-8") as fh:  # written outside memtomem
        fh.write(_SECRET + "\n")
    before = source.read_bytes()
    _limit(monkeypatch, len(before) - 1)
    ctx = StubCtx(AppContext.from_components(comp))

    result = await memory_crud.mem_add("gamma entry", file=str(source), ctx=ctx)

    assert result.startswith("Error"), result
    assert "source_too_large" not in result, result
    assert list(_holds(comp).values()) == [REDACTION_BLOCKED_HOLD], _holds(comp)
    assert source.read_bytes() == before


# ── scratch promote, review approve, agent share ─────────────────────────


@pytest.mark.parametrize("over", [-1, 5], ids=["already_past", "crossing"])
async def test_mcp_scratch_promote_refuses_and_keeps_the_entry(day_file, monkeypatch, over):
    from memtomem.server.tools.scratch import mem_scratch_promote

    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) + over)
    detail = append_source_too_large_detail if over < 0 else append_too_large_detail
    await comp.storage.scratch_set("note", "zqpromoted")
    ctx = StubCtx(AppContext.from_components(comp))
    index, invalidated = _quiet(monkeypatch, comp)

    result = await mem_scratch_promote("note", ctx=ctx)

    assert result == f"Error: {detail(limit)}", result
    assert source.read_bytes() == before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
    entry = await comp.storage.scratch_get("note")
    assert entry is not None and entry["value"] == "zqpromoted"
    assert entry["promoted"] is False, entry


@pytest.mark.parametrize("over", [-1, 5], ids=["already_past", "crossing"])
async def test_web_scratch_promote_refuses_and_keeps_the_entry(day_file, monkeypatch, over):
    comp, _mem_dir, source = day_file
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) + over)
    detail = append_source_too_large_detail if over < 0 else append_too_large_detail
    await comp.storage.scratch_set("note", "zqpromoted")
    index, invalidated = _quiet(monkeypatch, comp)

    async with _web_client(comp) as client:
        resp = await client.post("/api/scratch/note/promote", json={})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == detail(limit), resp.text
    assert source.read_bytes() == before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
    entry = await comp.storage.scratch_get("note")
    assert entry is not None and entry["value"] == "zqpromoted"
    assert entry["promoted"] is False, entry


@pytest.mark.parametrize("over", [-1, 5], ids=["already_past", "crossing"])
async def test_review_approve_refuses_and_returns_the_candidate_to_pending(
    day_file, monkeypatch, over
):
    import click

    from memtomem.cli.review_cmd import _decide
    from memtomem.formation import propose_memory_candidate

    comp, _mem_dir, source = day_file
    _patch_cli_components(monkeypatch, comp)
    before = source.read_bytes()
    limit = _limit(monkeypatch, len(before) + over)
    detail = append_source_too_large_detail if over < 0 else append_too_large_detail
    candidate, _created = await propose_memory_candidate(
        comp.storage,
        "Decision: zqapproved fact",
        source="test",
        source_ref="ref-1",
        idempotency_key="proposal-1",
    )
    index, invalidated = _quiet(monkeypatch, comp)

    with pytest.raises(click.ClickException) as refused:
        await _decide(candidate["id"], "approved", "alice", "")

    assert refused.value.message == detail(limit)
    assert source.read_bytes() == before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
    after = await comp.storage.get_memory_candidate(candidate["id"])
    assert after is not None and after["status"] == "pending", after


async def test_agent_share_does_not_create_a_copy_too_large_to_index(day_file, monkeypatch):
    from memtomem.cli.agent_cmd import _run_share
    from test_excluded_target_writes import _cli

    comp, mem_dir, source = day_file
    (chunk,) = await comp.storage.list_chunks_by_source(source)
    _patch_cli_components(monkeypatch, comp)
    files_before = _snapshot(mem_dir)
    limit = _limit(monkeypatch, 16)
    index, invalidated = _quiet(monkeypatch, comp)

    result = await _cli(_run_share(str(chunk.id), "shared", False))

    assert result == append_too_large_detail(limit), result
    assert _snapshot(mem_dir) == files_before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
