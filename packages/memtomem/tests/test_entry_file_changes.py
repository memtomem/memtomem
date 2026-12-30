"""ADR-0051 §2: an entry file is changed so that no failure loses text and git still merges."""

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import StubCtx
from memtomem.server.component_factory import close_components, create_components
from memtomem.cli.mem_cmd import _ENTRY_FILES_RULES
from memtomem.config import Mem2MemConfig
from memtomem.memory_scope import (
    RETIRED_ENTRY_LINE,
    day_file_declaration,
    is_entry_file,
)
from memtomem.server.context import AppContext
from memtomem.tools import entry_replacement as entry_replacement_module
from memtomem.tools.entry_replacement import successor_text
from memtomem.tools.memory_writer import SourceRemovedError
from test_entry_files import MARKER, _mcp_add, _memories, _today, _write_marker
from test_entry_files import opted_in, project  # noqa: F401  (fixtures)
from test_excluded_target_writes import _web_client

BODY = "\n".join(
    f"Line {n} of a memory long enough for git to call two copies similar." for n in range(12)
)
EDITED = BODY.replace("Line 3 ", "Line three, corrected, ")


RETIRED = b"<!-- memtomem: replaced -->\n"


def _said(resp) -> str:
    """The answer as a person reads it: JSON doubles the backslashes of a Windows path."""
    return resp.text if resp.status_code == 200 else str(resp.json()["detail"])


async def _edit(p, chunk, text: str, surface: str = "mcp") -> tuple[bool, str]:
    if surface == "web":
        async with _web_client(p.comp) as client:
            resp = await client.patch(
                f"/api/chunks/{chunk.id}",
                json={"new_content": text, "confirm_project_shared": True},
            )
        return resp.status_code == 200, _said(resp)
    from memtomem.server.tools.memory_crud import mem_edit

    ctx = StubCtx(AppContext.from_components(p.comp))
    result = await mem_edit(
        chunk_id=str(chunk.id), new_content=text, confirm_project_shared=True, ctx=ctx
    )
    return not result.startswith("Error"), result


async def _delete(p, chunk, surface: str = "mcp") -> tuple[bool, str]:
    if surface == "web":
        async with _web_client(p.comp) as client:
            resp = await client.delete(f"/api/chunks/{chunk.id}?confirm_project_shared=true")
        return resp.status_code == 200, _said(resp)
    from memtomem.server.tools.memory_crud import mem_delete

    ctx = StubCtx(AppContext.from_components(p.comp))
    result = await mem_delete(chunk_id=str(chunk.id), confirm_project_shared=True, ctx=ctx)
    return not result.startswith("Error"), result


async def _added(p, text: str = BODY, **kw):
    """One saved entry: its file and its chunk."""
    before = set(_memories(p.tier))
    result = await _mcp_add(p, text, title="Deploys", **kw)
    assert not result.startswith("Error"), result
    (path,) = set(_memories(p.tier)) - before
    (chunk,) = await p.comp.storage.list_chunks_by_source(path)
    return path, chunk


surfaces = pytest.mark.parametrize("surface", ["mcp", "web"])


@surfaces
async def test_an_edit_goes_to_a_new_file_and_retires_the_old_one(opted_in, surface):  # noqa: F811
    old, chunk = await _added(opted_in, tags=["ops"], namespace="shared:proj")
    before = old.read_text(encoding="utf-8")

    ok, answer = await _edit(opted_in, chunk, EDITED, surface)

    assert ok, answer
    assert old.read_bytes() == RETIRED
    (new,) = set(_memories(opted_in.tier)) - {old}
    assert is_entry_file(new) and day_file_declaration(new) == ("shared:proj", True)
    assert new.read_text(encoding="utf-8") == before.replace(BODY, EDITED)
    storage = opted_in.comp.storage
    assert await storage.list_chunks_by_source(old) == []
    (row,) = await storage.list_chunks_by_source(new)
    assert row.content == EDITED
    assert row.metadata.namespace == "shared:proj"
    assert set(row.metadata.tags) == {"ops", "author:Jay"}
    if surface == "web":
        assert str(row.id) in answer and "Line three" in answer
    else:
        assert str(new) in answer


@surfaces
async def test_the_edited_entry_can_be_edited_again(opted_in, surface):  # noqa: F811
    first, chunk = await _added(opted_in)
    assert (await _edit(opted_in, chunk, "second text", surface))[0]
    (second,) = set(_memories(opted_in.tier)) - {first}
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(second)
    ok, answer = await _edit(opted_in, chunk, "third text", surface)
    assert ok, answer
    (third,) = set(_memories(opted_in.tier)) - {first, second}
    assert third.read_text(encoding="utf-8").count("> created:") == 1
    assert first.read_bytes() == second.read_bytes() == RETIRED


async def _batch(p, *texts: str, **kw) -> str:
    from memtomem.server.tools.memory_crud import mem_batch_add

    ctx = StubCtx(AppContext.from_components(p.comp))
    return await mem_batch_add(
        entries=[{"key": "Same title", "value": t} for t in texts],
        scope="project_shared",
        confirm_project_shared=True,
        ctx=ctx,
        **kw,
    )


async def _long(p, surface: str) -> tuple[Path, list]:
    """One memory long enough to be several chunks."""
    text = "\n\n".join(f"Paragraph {n}. " + "word " * 180 for n in range(6))
    await _mcp_add(p, text, title="Long")
    (path,) = _memories(p.tier)
    chunks = await p.comp.storage.list_chunks_by_source(path)
    assert len(chunks) > 1
    return path, sorted(chunks, key=lambda c: c.metadata.start_line)


@surfaces
async def test_a_part_of_a_long_memory_is_not_deleted(opted_in, surface):  # noqa: F811
    """Cutting lines out in place would conflict; the answer says what works instead."""
    path, chunks = await _long(opted_in, surface)
    before = path.read_bytes()
    for chunk in (chunks[0], chunks[1], chunks[-1]):
        ok, answer = await _delete(opted_in, chunk, surface)
        assert not ok and "only deleted whole" in answer and str(path) in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before
    storage = opted_in.comp.storage
    assert len(await storage.list_chunks_by_source(path)) == len(chunks)

    # The way it names for the whole memory.
    path.write_bytes(RETIRED)
    await opted_in.comp.index_engine.index_file(path)
    assert await storage.list_chunks_by_source(path) == []


@surfaces
@pytest.mark.parametrize(
    "added", ["\n## B\n\n> created: 2026-01-02T03:04:05+00:00\n", "\none more paragraph\n"]
)
async def test_text_the_index_has_not_seen_is_not_deleted_with_the_memory(
    opted_in,  # noqa: F811
    surface,
    added,
):
    """One stored row, and text that somebody added in an editor since."""
    path, chunk = await _added(opted_in)
    with open(path, "a", encoding="utf-8") as f:
        f.write(added)
    before = path.read_bytes()
    ok, answer = await _delete(opted_in, chunk, surface)
    assert not ok and "only deleted whole" in answer, answer
    assert path.read_bytes() == before


@surfaces
async def test_a_note_right_below_the_header_is_text(opted_in, surface):  # noqa: F811
    opted_in.comp.config.indexing.min_chunk_tokens = 0
    await _mcp_add(opted_in, "# Deployment\n\nTuesday", title="A", tags=["ops"])
    (path,) = _memories(opted_in.tier)
    rows = await opted_in.comp.storage.list_chunks_by_source(path)
    (chunk,) = [row for row in rows if "Tuesday" in row.content]
    text = path.read_text(encoding="utf-8")
    tags = next(row for row in text.splitlines() if row.startswith("> tags:"))
    path.write_text(text.replace(f"{tags}\n\n", f"{tags}\n> a note by hand\n", 1), encoding="utf-8")
    before = path.read_bytes()
    assert before.count(b"by hand") == 1
    ok, answer = await _delete(opted_in, chunk, surface)
    assert not ok and "only deleted whole" in answer, answer
    assert path.read_bytes() == before


@surfaces
async def test_an_old_file_replaced_by_a_link_is_not_called_deleted(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    other = path.with_name(f"{_today()}-ffffffffffff.md")
    other.write_bytes(RETIRED)
    rewrite = entry_replacement_module.rewrite_whole_file

    def _then_link(*args):
        result = rewrite(*args)
        path.unlink()
        path.symlink_to(other)
        return result

    opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _then_link)
    ok, answer = await _delete(opted_in, chunk, surface)
    assert not ok and "was not confirmed" in answer, answer


async def test_an_edit_of_a_later_section_answers_with_that_section(opted_in):  # noqa: F811
    opted_in.comp.config.indexing.min_chunk_tokens = 0
    await _mcp_add(opted_in, "first part\n\n### Later\n\nold text", title="A", tags=["ops"])
    (path,) = _memories(opted_in.tier)
    rows = await opted_in.comp.storage.list_chunks_by_source(path)
    (chunk,) = [row for row in rows if "old text" in row.content]
    ok, answer = await _edit(opted_in, chunk, "# Deployment\n\nTuesday", "web")
    assert ok and "Tuesday" in answer and "first part" not in answer, answer


@surfaces
async def test_a_failed_write_of_unknown_outcome_is_not_called_unchanged(opted_in, surface):  # noqa: F811
    _path, chunk = await _added(opted_in)

    def _fails(*_a, **_k):
        raise OSError("disk full")

    opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _fails)
    opted_in.monkeypatch.setattr(entry_replacement_module, "certainly_absent", lambda _p: False)
    ok, answer = await _edit(opted_in, chunk, EDITED, surface)
    assert not ok and "look at both files" in answer and "nothing was changed" not in answer


def test_only_a_missing_path_is_certainly_absent(tmp_path, monkeypatch):
    from memtomem.shared_entry import certainly_absent

    assert certainly_absent(tmp_path / "none") and not certainly_absent(tmp_path)

    def _denied(_self):
        raise PermissionError("no")

    monkeypatch.setattr(type(tmp_path), "lstat", _denied)
    assert not certainly_absent(tmp_path / "none")


async def test_a_cancelled_change_that_failed_is_in_the_log(opted_in, caplog):  # noqa: F811
    import asyncio

    path, chunk = await _added(opted_in)
    loop = asyncio.get_running_loop()

    def _cancel_and_fail(target, *_args):
        loop.call_soon_threadsafe(task.cancel)
        target.write_bytes(b"cut")
        raise OSError("disk full")

    opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _cancel_and_fail)
    task = asyncio.ensure_future(_delete(opted_in, chunk))
    with pytest.raises(asyncio.CancelledError):
        await task
    said = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any(str(path) in line and "disk full" in line for line in said), said


@surfaces
async def test_a_generated_header_is_no_second_part(opted_in, surface):  # noqa: F811
    """Text that begins with its own heading leaves the header a chunk of its own."""
    from memtomem.tools.memory_writer import append_entry, read_for_append

    # Otherwise the two are merged into one chunk when they are short.
    opted_in.comp.config.indexing.min_chunk_tokens = 0
    path = opted_in.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    append_entry(path, "# Deployment\n\nTuesday", title="A", judged=read_for_append(path))
    await opted_in.comp.index_engine.index_file(path)
    rows = await opted_in.comp.storage.list_chunks_by_source(path)
    assert len(rows) == 2
    header, body = sorted(rows, key=lambda row: "Tuesday" in row.content)
    ok, answer = await _delete(opted_in, header, surface)
    assert not ok and "only deleted whole" in answer, answer
    ok, answer = await _delete(opted_in, body, surface)
    assert ok, answer
    assert path.read_bytes() == RETIRED


def _only_starts(*args, **_kw):
    """The disk fills up after the first bytes of a new file."""
    args[0].write_bytes(args[1][0].encode()[:20])
    raise OSError("disk full")


@surfaces
@pytest.mark.parametrize("lost", ["removed", "cut", "swapped"])
async def test_the_old_text_stays_when_the_new_file_does_not_hold_it(opted_in, surface, lost):  # noqa: F811
    """Between the two steps somebody else can still touch the new file."""
    old, chunk = await _added(opted_in)
    before = old.read_bytes()
    index_file = opted_in.comp.index_engine.index_file

    async def _index(path, **kw):
        stats = await index_file(path, **kw)
        if Path(path) != old:
            text = Path(path).read_text(encoding="utf-8")
            Path(path).write_text("short") if lost == "cut" else Path(path).unlink()
            if lost == "swapped":  # Equal text, but not the file that was written.
                keep = Path(path).with_name("other.txt")
                keep.write_text(text, encoding="utf-8")
                Path(path).symlink_to(keep)
        return stats

    opted_in.monkeypatch.setattr(opted_in.comp.index_engine, "index_file", _index)
    ok, answer = await _edit(opted_in, chunk, EDITED, surface)
    assert not ok and "look at both files" in answer and str(old) in answer, answer
    assert old.read_bytes() == before


@surfaces
async def test_a_deleted_entry_keeps_one_line(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    ok, answer = await _delete(opted_in, chunk, surface)
    assert ok, answer
    assert path.read_bytes() == RETIRED
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


@surfaces
async def test_without_the_marker_changes_stay_in_place(project, surface):  # noqa: F811
    path, chunk = await _added(project)
    text = path.read_text(encoding="utf-8")
    ok, answer = await _edit(project, chunk, EDITED, surface)
    assert ok, answer
    assert _memories(project.tier) == [path]
    assert path.read_text(encoding="utf-8") == text.replace(BODY, EDITED)
    (chunk,) = await project.comp.storage.list_chunks_by_source(path)
    ok, answer = await _delete(project, chunk, surface)
    assert ok, answer
    # The blank line before the entry's heading stays, as it does today.
    assert path.read_text(encoding="utf-8") == "\n"


@surfaces
async def test_an_unusable_marker_refuses_both_changes(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    _write_marker(opted_in.root, "{")
    for ok, answer in (
        await _edit(opted_in, chunk, EDITED, surface),
        await _delete(opted_in, chunk, surface),
    ):
        assert not ok and "shared-memory.json" in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before


# ── failures ─────────────────────────────────────────────────────────────


@surfaces
@pytest.mark.parametrize(
    "fails",
    ["create", "partly written", "index_new", "index_new_quietly", "empty", "index_old"],
)
async def test_no_failure_loses_text(opted_in, surface, fails):  # noqa: F811
    old, chunk = await _added(opted_in)
    before = old.read_bytes()
    engine = opted_in.comp.index_engine
    index_file = engine.index_file
    indexed: list[Path] = []

    async def _index(path, **kw):
        indexed.append(Path(path))
        new = Path(path) != old
        if fails == "index_new" and new:
            raise RuntimeError("no index for the new file")
        if fails == "index_old" and not new and indexed.count(old) == 1:
            raise RuntimeError("no index for the old file")
        stats = await index_file(path, **kw)
        if fails == "index_new_quietly" and new:
            return dataclasses.replace(stats, errors=("embedding failed",))
        return stats

    opted_in.monkeypatch.setattr(engine, "index_file", _index)

    def _refuse(*_a, **_k):
        if fails == "empty":
            raise SourceRemovedError("the old file is gone")
        raise OSError("disk full")

    if fails == "create":
        opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _refuse)
    elif fails == "partly written":
        opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _only_starts)
    elif fails == "empty":
        opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _refuse)

    ok, answer = await _edit(opted_in, chunk, EDITED, surface)

    assert not ok, answer
    assert old.read_bytes() == (RETIRED if fails == "index_old" else before)
    new = set(_memories(opted_in.tier)) - {old}
    if fails == "create":
        assert new == set() and "nothing was changed" in answer
        return
    (path,) = new
    if fails == "partly written":
        assert str(path) in answer and str(old) in answer and "whole or in part" in answer, answer
        return
    assert EDITED in path.read_text(encoding="utf-8")
    for said in (str(path), str(old), "Do not repeat the edit"):
        assert said in answer, answer


@surfaces
@pytest.mark.parametrize("act", ["edit", "delete"])
@pytest.mark.parametrize("holds", ["the earlier text", "a part of it", "another program's text"])
async def test_a_retirement_that_fails_says_what_is_known_and_puts_nothing_back(
    opted_in,  # noqa: F811
    surface,
    act,
    holds,
):
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    left = {"the earlier text": before, "a part of it": before[:20]}.get(holds, b"theirs\n")

    def _fails(target, *_args):
        target.write_bytes(left)
        raise OSError("disk full")

    opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _fails)
    ok, answer = await _act_on(opted_in, chunk, act, surface)
    assert not ok and "disk full" in answer and str(path) in answer, answer
    certain = act == "delete" and holds == "the earlier text"
    assert ("keeps the earlier text" in answer) == (holds == "the earlier text"), answer
    assert ("was not confirmed" in answer) == (not certain), answer
    assert path.read_bytes() == left
    new = set(_memories(opted_in.tier)) - {path}
    assert len(new) == (act == "edit") and all(str(f) in answer for f in new)


async def _act_on(p, chunk, act: str, surface: str) -> tuple[bool, str]:
    if act == "edit":
        return await _edit(p, chunk, EDITED, surface)
    return await _delete(p, chunk, surface)


@surfaces
@pytest.mark.parametrize("act", ["edit", "delete"])
@pytest.mark.parametrize("how", ["not indexed", "old text back", "new text gone", "marker gone"])
async def test_success_is_read_back_from_the_disk_and_the_index(
    opted_in,  # noqa: F811
    surface,
    act,
    how,
):
    """The engine reports a missing, relinked or skipped file without an error."""
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    engine = opted_in.comp.index_engine
    index_file = engine.index_file
    if how == "new text gone" and act == "delete":
        pytest.skip("a delete writes no new file")

    async def _index(target, **kw):
        if Path(target) != path:
            return await index_file(target, **kw)
        if how == "not indexed":
            return dataclasses.replace(await index_file(opted_in.user / "none.md"), errors=())
        stats = await index_file(target, **kw)
        if how == "old text back":
            path.write_bytes(before)
        elif how == "new text gone":
            (new,) = set(_memories(opted_in.tier)) - {path}
            new.unlink()
        elif how == "marker gone":
            (opted_in.root / ".memtomem" / "shared-memory.json").unlink()
        return stats

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    ok, answer = await _act_on(opted_in, chunk, act, surface)
    assert not ok and "was not confirmed" in answer and str(path) in answer, answer


@pytest.mark.parametrize("act", ["edit", "delete"])
async def test_a_cancelled_retirement_is_indexed_first(opted_in, act):  # noqa: F811
    """With the line on disk and the rows kept, search would go on finding the memory."""
    import asyncio

    path, chunk = await _added(opted_in)
    rewrite = entry_replacement_module.rewrite_whole_file
    loop = asyncio.get_running_loop()

    def _then_cancel(*args):
        result = rewrite(*args)
        loop.call_soon_threadsafe(task.cancel)
        return result

    opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _then_cancel)
    task = asyncio.ensure_future(_act_on(opted_in, chunk, act, "mcp"))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert path.read_bytes() == RETIRED
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


@surfaces
async def test_an_edit_that_starts_with_its_own_heading_answers_with_the_new_text(
    opted_in,  # noqa: F811
    surface,
):
    _path, chunk = await _added(opted_in, tags=["ops"])
    ok, answer = await _edit(opted_in, chunk, "# Deployment\n\nTuesday", surface)
    assert ok, answer
    if surface == "web":
        assert "Tuesday" in answer and "Line 3" not in answer


@surfaces
async def test_a_hashtag_is_text_and_not_a_heading(opted_in, surface):  # noqa: F811
    _path, chunk = await _added(opted_in, "#urgent")
    ok, answer = await _delete(opted_in, chunk, surface)
    assert ok, answer


@surfaces
@pytest.mark.parametrize("act", ["edit", "delete"])
@pytest.mark.parametrize("change", ["leaves", "breaks"])
@pytest.mark.parametrize("when", ["before the new file", "before the old file"])
async def test_a_marker_that_changes_meanwhile_stops_the_change(
    opted_in,  # noqa: F811
    surface,
    act,
    change,
    when,
):
    """Without the marker the line would be ordinary text, and found by a search."""
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    cls = entry_replacement_module.EntryReplacement
    step = "_target" if when == "before the new file" else "_flush"
    if act == "delete":
        step = "_refuse_a_part"
    real = getattr(cls, step)

    def _then_the_marker(*args):
        result = real(*args)
        marker = opted_in.root / ".memtomem" / "shared-memory.json"
        marker.unlink() if change == "leaves" else marker.write_text("{")
        return result

    # ``_flush`` is static.
    patched = staticmethod(_then_the_marker) if step == "_flush" else _then_the_marker
    opted_in.monkeypatch.setattr(cls, step, patched)
    ok, answer = await _act_on(opted_in, chunk, act, surface)
    assert not ok and "shared-memory.json" in answer, answer
    assert path.read_bytes() == before
    new = set(_memories(opted_in.tier)) - {path}
    assert len(new) == (act == "edit" and when == "before the old file")
    assert all(str(f) in answer for f in new)


async def test_an_old_file_changed_meanwhile_is_not_emptied(opted_in):  # noqa: F811
    """The new file holds the text that was read; what somebody added since is only in the old one."""
    old, chunk = await _added(opted_in)
    create = entry_replacement_module.append_blocks

    def _create_then_append(*args, **kw):
        result = create(*args, **kw)
        with open(old, "a", encoding="utf-8") as f:
            f.write("\nadded by an editor\n")
        return result

    opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _create_then_append)
    ok, answer = await _edit(opted_in, chunk, EDITED)
    assert not ok and "Do not repeat the edit" in answer
    assert "added by an editor" in old.read_text(encoding="utf-8")


@surfaces
async def test_an_edit_the_guard_refuses_writes_no_file(opted_in, surface):  # noqa: F811
    """A secret split across the edit and the text it joins is only visible in the whole file."""
    old, chunk = await _added(opted_in)
    before = old.read_bytes()
    from memtomem import privacy

    hit = privacy.scan("AKIA" + "ABCDEFGHIJKLMNOP")
    real = privacy.scan
    opted_in.monkeypatch.setattr(
        privacy,
        "scan",
        lambda text, **kw: (
            hit if "Line three" in text and "> created:" in text else real(text, **kw)
        ),
    )
    ok, answer = await _edit(opted_in, chunk, EDITED, surface)
    assert not ok, answer
    assert _memories(opted_in.tier) == [old] and old.read_bytes() == before


# ── the header line ──────────────────────────────────────────────────────

WHEN = "> created: 2026-01-02T03:04:05+00:00"
OLD = f"""\n## Old title\n\n{WHEN}\n> tags: ["a", "author:Jay"]\n\nold body\n"""


@pytest.mark.parametrize(
    ("edited", "expected"),
    [
        (
            OLD.replace("old body", "new body"),
            f"""\n## Old title\n\n{WHEN}\n> tags: ["a", "author:Jay"]\n\nnew body\n""",
        ),
        # The heading and header were replaced by the edit.
        (
            "## A\n\nbody\n",
            f"""## A\n\n{WHEN}\n> tags: ["author:Jay"]\n\nbody\n""",
        ),
        # A quotation is text, whatever it says.
        (
            "## A\n\n> replaces: 0123456789ab\n\nbody\n",
            f"""## A\n\n{WHEN}\n> tags: ["author:Jay"]\n\n> replaces: 0123456789ab\n\nbody\n""",
        ),
        # Somebody added frontmatter by hand; it stays first.
        (
            f"---\ntags: [x]\n---\n{OLD}",
            f"---\ntags: [x]\n---\n{OLD}",
        ),
        # When it was created is not the edit's to say.
        (
            """## A\n\n> created: 2030-01-01T00:00:00+00:00\n> tags: ["b"]\n\nbody\n""",
            f"""## A\n\n{WHEN}\n> tags: ["b", "author:Jay"]\n\nbody\n""",
        ),
        # An author the edit names is the caller's.
        (
            f"""## A\n\n{WHEN}\n> tags: ["author:Kim"]\n\nbody\n""",
            f"""## A\n\n{WHEN}\n> tags: ["author:Kim"]\n\nbody\n""",
        ),
    ],
)
def test_the_header_of_a_successor(edited, expected):
    assert successor_text(edited, OLD, "author:Jay") == expected


def test_a_successor_without_a_known_author_names_none():
    old = OLD.replace('\n> tags: ["a", "author:Jay"]', "")
    assert successor_text(old, old, None) == old


# ── two clones ───────────────────────────────────────────────────────────


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    assert not check or result.returncode == 0, f"git {args}: {result.stdout}{result.stderr}"
    return result


@pytest.fixture
async def clones(tmp_path, monkeypatch):
    """``make(marker)``: a repository with one shared memory, cloned to two machines."""
    from helpers import isolate_memtomem_env, set_home

    isolate_memtomem_env(monkeypatch)
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opened = []

    async def machine(name: str, origin: Path):
        root = (tmp_path / name).resolve()
        _git(tmp_path, "clone", "-q", str(origin), str(root))
        _git(root, "config", "user.name", name)
        _git(root, "config", "user.email", f"{name}@example.com")
        tier = root / ".memtomem" / "memories"
        config = Mem2MemConfig()
        config.storage.sqlite_path = tmp_path / f"{name}.db"
        config.indexing.memory_dirs = [tmp_path / f"{name}-user"]
        config.indexing.project_memory_dirs = [tier]
        config.embedding.dimension = 1024
        config.search.enable_dense = False
        comp = await create_components(config, load_ambient_config=False)
        opened.append(comp)
        (tmp_path / f"{name}-user").mkdir()
        return SimpleNamespace(comp=comp, root=root, tier=tier, monkeypatch=monkeypatch)

    async def make(marker: bool = True):
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        author = await machine("author", origin)
        author.tier.mkdir(parents=True)
        (author.root / ".gitignore").write_text(".memtomem/memories/**/.*.lock\n")
        if marker:
            _write_marker(author.root, MARKER)
        monkeypatch.chdir(author.root)
        await _added(author)
        _git(author.root, "add", "-A")
        _git(author.root, "commit", "-qm", "start")
        _git(author.root, "push", "-q", "origin", "HEAD:main")
        pair = [await machine(name, origin) for name in ("ann", "bob")]
        for p in pair:
            await p.comp.index_engine.index_path(p.tier)
        return pair

    yield make
    for comp in opened:
        await close_components(comp)


async def _act(p, action: str) -> None:
    p.monkeypatch.chdir(p.root)
    if action == "add":
        result = await _mcp_add(p, f"A new memory from {p.root.name}")
        assert not result.startswith("Error"), result
    else:
        rows = [
            c
            for f in _memories(p.tier)
            for c in await p.comp.storage.list_chunks_by_source(f)
            if "Line 0" in c.content
        ]
        (chunk,) = rows
        edited = BODY.replace("Line 3 ", f"Line three, as {p.root.name} says, ")
        ok, answer = await _edit(p, chunk, edited) if action == "edit" else await _delete(p, chunk)
        assert ok, answer
    _git(p.root, "add", "-A")
    _git(p.root, "commit", "-qm", f"{action} by {p.root.name}")


def _combine(ann: Path, bob: Path, how: str) -> bool:
    """Bring bob's commit into ann's branch; whether it went in without a conflict."""
    _git(ann, "fetch", "-q", str(bob), "+main:bob")
    if how == "rebase":
        _git(ann, "checkout", "-q", "bob")
        done = _git(ann, "rebase", "main", check=False)
    else:
        args = {
            "merge": ["merge", "--no-edit", "bob"],
            "squash": ["merge", "--squash", "bob"],
            "cherry-pick": ["cherry-pick", "--allow-empty", "--keep-redundant-commits", "bob"],
        }[how]
        done = _git(ann, *args, check=False)
        if how == "squash" and done.returncode == 0:
            _git(ann, "commit", "-qm", "squash", "--allow-empty")
    return done.returncode == 0 and not _git(ann, "status", "--porcelain").stdout


HOW = ["merge", "rebase", "squash", "cherry-pick"]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(
    ("ann_does", "bob_does", "kept"),
    [
        ("add", "add", ["Line 3 ", "from ann", "from bob"]),
        ("edit", "edit", ["as ann says", "as bob says"]),
        ("edit", "delete", ["as ann says"]),
        ("delete", "edit", ["as bob says"]),
        ("delete", "delete", []),
    ],
)
async def test_two_clones_merge_without_a_conflict(clones, how, ann_does, bob_does, kept):
    ann, bob = await clones()
    await _act(ann, ann_does)
    await _act(bob, bob_does)

    assert _combine(ann.root, bob.root, how)

    text = "".join(f.read_text(encoding="utf-8") for f in _memories(ann.tier))
    said = ["Line 3 ", "from ann", "from bob", "as ann says", "as bob says"]
    assert [phrase for phrase in said if phrase in text] == kept
    assert "<<<<" not in text

    # And the merged tree indexes to exactly those memories.
    await ann.comp.index_engine.index_path(ann.tier)
    rows = [
        c.content
        for f in _memories(ann.tier)
        for c in await ann.comp.storage.list_chunks_by_source(f)
    ]
    assert len(rows) == len(kept)


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(
    ("ann_does", "bob_does"), [("add", "add"), ("edit", "edit"), ("edit", "delete")]
)
async def test_the_day_file_conflicts_where_entry_files_do_not(clones, how, ann_does, bob_does):
    """The control: the same steps without the marker, so the test above can fail."""
    ann, bob = await clones(marker=False)
    await _act(ann, ann_does)
    await _act(bob, bob_does)
    assert not _combine(ann.root, bob.root, how)


async def _change(p, needle: str, action: str) -> None:
    """``action`` on the one memory whose text holds ``needle``, committed."""
    p.monkeypatch.chdir(p.root)
    (chunk,) = [
        c
        for f in _memories(p.tier)
        for c in await p.comp.storage.list_chunks_by_source(f)
        if needle in c.content
    ]
    ok, answer = (
        await _edit(p, chunk, f"{chunk.content}\nchanged by {p.root.name}")
        if action == "edit"
        else await _delete(p, chunk)
    )
    assert ok, answer
    _git(p.root, "add", "-A")
    _git(p.root, "commit", "-qm", f"{action} {needle}")


async def _live(p) -> list[str]:
    """What the merged tree indexes to, from the files alone."""
    await p.comp.index_engine.index_path(p.tier, force=True)
    rows = [
        c.content for f in _memories(p.tier) for c in await p.comp.storage.list_chunks_by_source(f)
    ]
    return sorted(rows)


UNION = "\n".join([*_ENTRY_FILES_RULES[1][2], ""])


async def _with_union(clones):
    """Two clones of a repository set up as ``mm mem init --entry-files`` sets one up."""
    ann, bob = await clones()
    (ann.root / ".gitattributes").write_text(UNION)
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "rules")
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    return ann, bob


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(
    ("ann_does", "bob_does", "expected"),
    [
        (("item b", "edit"), ("item c", "edit"), ["item a", "item b*ann", "item c*bob"]),
        (("item a", "delete"), ("item b", "delete"), ["item c"]),
        (("item a", "edit"), ("item b", "delete"), ["item a*ann", "item c"]),
        (("item a", "edit"), ("item a", "delete"), ["item a*ann", "item b", "item c"]),
        (("item a", "delete"), ("item a", "delete"), ["item b", "item c"]),
    ],
)
async def test_items_of_one_batch_change_apart(clones, how, ann_does, bob_does, expected):
    ann, bob = await _with_union(clones)
    ann.monkeypatch.chdir(ann.root)
    assert not (await _batch(ann, "item a", "item b", "item c")).startswith("Error")
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "batch")
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    await bob.comp.index_engine.index_path(bob.tier)
    await _change(ann, *ann_does)
    await _change(bob, *bob_does)

    assert _combine(ann.root, bob.root, how)

    def text(name: str) -> str:
        item, _, who = name.partition("*")
        return f"{item}\nchanged by {who}" if who else item

    assert await _live(ann) == sorted([BODY, *map(text, expected)])


@pytest.mark.parametrize("how", ["merge", "rebase"])
@pytest.mark.parametrize("action", ["edit", "delete"])
@pytest.mark.parametrize("who", ["own branch", "another person"])
async def test_a_change_after_a_squash_merge_stays_made(clones, how, action, who):
    """git has no common version of the file then, and took the text back over an empty one."""
    ann, bob = await _with_union(clones)
    _git(bob.root, "checkout", "-qb", "feature")
    await _act(bob, "add")
    _git(bob.root, "branch", "-f", "main", "feature")
    assert _combine(ann.root, bob.root, "squash")
    changer = bob if who == "own branch" else ann
    await changer.comp.index_engine.index_path(changer.tier)
    await _change(changer, "from bob", action)

    # bob's old branch and the squashed main meet again.
    _git(bob.root, "fetch", "-q", str(ann.root), "+main:squashed")
    command = ["merge", "--no-edit", "squashed"] if how == "merge" else ["rebase", "squashed"]
    assert _git(bob.root, *command, check=False).returncode == 0
    assert not _git(bob.root, "status", "--porcelain").stdout

    text = "A new memory from bob"
    changed = [f"{text}\nchanged by {changer.root.name}"] if action == "edit" else []
    assert await _live(bob) == sorted([BODY, *changed])


async def test_the_documented_limit_an_edit_picked_without_its_memory_conflicts(clones):
    ann, bob = await _with_union(clones)
    await _act(bob, "add")
    await _change(bob, "from bob", "edit")
    _git(ann.root, "fetch", "-q", str(bob.root), "+main:bob")
    assert _git(ann.root, "cherry-pick", "bob", check=False).returncode != 0


# ── the retired line ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "{line}\n",
        "{line}\n\n## A\n\nold text\n",
        "\n## A\n\nold text\n{line}\n",
        "\n## A\n{line}\n\nold text",
        "\r\n## A\r\n{line}\r\nold text",
    ],
)
async def test_the_line_retires_an_entry_file_wherever_it_is(opted_in, text):  # noqa: F811
    path, _chunk = await _added(opted_in)
    path.write_bytes(text.format(line=RETIRED_ENTRY_LINE).encode())
    before = path.read_bytes()
    await opted_in.comp.index_engine.index_file(path)
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []
    # Left as git merged it: rewriting would dirty the checkout.
    assert path.read_bytes() == before


async def test_the_line_is_ordinary_text_anywhere_else(opted_in):  # noqa: F811
    engine = opted_in.comp.index_engine
    held = f"## A\n\nold text\n{RETIRED_ENTRY_LINE}\nmore\n"
    day = _today()
    entry = f"{day}/{day}-0123456789ab.md"
    (opted_in.root / ".memtomem" / "memories.local").mkdir()
    local = opted_in.root / ".memtomem" / "memories.local"
    opted_in.comp.config.indexing.project_memory_dirs.append(local)
    for path in (opted_in.tier / f"{day}.md", opted_in.user / entry, local / entry):
        path.parent.mkdir(exist_ok=True)
        path.write_text(held, encoding="utf-8")
        assert engine.chunk_content(path, held), path
    entry_path = opted_in.tier / entry
    entry_path.parent.mkdir(exist_ok=True)
    assert engine.chunk_content(entry_path, held) == []
    assert engine.chunk_content(entry_path, held.replace("replaced -->", "replaced --> x"))
    (opted_in.root / ".memtomem" / "shared-memory.json").unlink()
    assert engine.chunk_content(entry_path, held)


@surfaces
async def test_an_edit_that_would_retire_its_own_entry_is_refused(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    ok, answer = await _edit(opted_in, chunk, f"a\n{RETIRED_ENTRY_LINE}\nb", surface)
    assert not ok and RETIRED_ENTRY_LINE in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before


async def test_a_cold_rebuild_restores_the_namespace(opted_in, tmp_path):  # noqa: F811
    """From the files alone: a teammate's index, or this one after its database is lost."""
    await _added(opted_in, namespace="shared:proj")
    (old, chunk) = await _added(opted_in, "to be edited", namespace="agent-runtime:planner")
    assert (await _edit(opted_in, chunk, "edited"))[0]

    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "rebuilt.db"
    config.indexing.memory_dirs = [opted_in.user]
    config.indexing.project_memory_dirs = [opted_in.tier]
    config.embedding.dimension = 1024
    config.search.enable_dense = False
    comp = await create_components(config, load_ambient_config=False)
    try:
        await comp.index_engine.index_path(opted_in.tier)
        found = {
            c.metadata.namespace: c.content
            for f in _memories(opted_in.tier)
            for c in await comp.storage.list_chunks_by_source(f)
        }
    finally:
        await close_components(comp)
    assert found == {"shared:proj": BODY, "agent-runtime:planner": "edited"}
    assert old.parent.name == _today()
