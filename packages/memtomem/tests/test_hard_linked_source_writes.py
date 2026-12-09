"""A memory file with more than one hard-linked name is not written in place (#3985).

The L2 sidecar is keyed on the resolved path (``memory_lock_path``), so a
symlinked alias shares its target's lock (#2130). A hard link has nothing to
resolve to: each name takes its own sidecar, and two memtomem writers going
through two names of one file were not serialized. An append through one name
could land between a rewrite's read and its truncate through the other and be
lost, and two appends could together pass the index size limit (#3916).

The writers now refuse a file whose descriptor reports more than one link, on
the descriptor they write through, before reading or writing it: a writer
whose ``fstat`` comes after a second name appeared refuses, so while the names
stay put no two of them write. The rollback of a failed rewrite follows the
same rule.

The module imports only names that exist before the change, so on the
unchanged code these tests fail at the write they pin, not at collection.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

import test_line_break_refusal as surfaces
from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.source_provenance import UnsupportedSourceError, source_span_hash
from memtomem.tools import memory_writer
from memtomem.tools.memory_writer import (
    RestoreOutcome,
    SourceBase,
    append_blocks,
    chunk_source_text,
    read_for_append,
    read_pre_image,
    remove_lines,
    replace_chunk_body,
    replace_lines,
    restore_pre_image_quietly,
    source_text_hash,
)
from test_append_judged_source import _holds
from test_append_size_limit import (
    SURFACES,
    _ledger,
    _mcp,
    _quiet,
    _refusal,
    _spy_claim,
    day_file,  # noqa: F401 - a fixture, used by name
)
from test_excluded_target_writes import _append, _patch_cli_components, _web_client

THREE = surfaces.THREE
spies = surfaces.spies


def _detail(links: int) -> str:
    """The refusal, spelled out here so a change to its text is a change to this test."""
    return (
        f"source_hard_linked: the source file has {links} hard-linked names, and memtomem "
        "does not keep writes through different names from overwriting each other, so nothing "
        "was written. Keep one name and remove the others, then retry through the name you "
        "kept; if the entries to change were indexed under a removed name, reindex the kept "
        "name first."
    )


def _links_supported(directory: Path) -> bool:
    probe = directory / "link-probe"
    probe.write_bytes(b"")
    try:
        os.link(probe, directory / "link-probe-2")
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.ENOTSUP, errno.EXDEV):
            return False
        raise
    assert os.stat(probe).st_nlink == 2
    return True


@pytest.fixture
def outside(tmp_path_factory) -> Path:
    """A directory outside every memory root, for the second name.

    Skips only when the filesystem itself refuses ``os.link``; every other
    ``os.link`` in this module runs uncaught, so a failure there fails the test.
    """
    directory = tmp_path_factory.mktemp("second-names")
    if not _links_supported(directory):
        pytest.skip("this filesystem does not make hard links")
    return directory


def _link(source: Path, outside: Path) -> Path:
    second = outside / f"alias-{source.name}"
    os.link(source, second)
    return second


# ── the writers ──────────────────────────────────────────────────────────


def test_an_append_to_a_hard_linked_file_writes_nothing(tmp_path, outside):
    source = tmp_path / "a.md"
    source.write_bytes(b"x\n")
    second = _link(source, outside)

    with pytest.raises(UnsupportedSourceError) as refused:
        append_blocks(source, ["new\n"], judged=read_for_append(source))

    assert str(refused.value) == _detail(2)
    assert source.read_bytes() == second.read_bytes() == b"x\n"


def test_an_append_decides_on_its_own_descriptor(tmp_path, outside, monkeypatch):
    """The second name appears after the append opened the file, before it writes."""
    source = tmp_path / "a.md"
    source.write_bytes(b"x\n")
    judged = read_for_append(source)
    real_open = memory_writer._open_judged_existing

    def open_then_link(path, judged):
        handle = real_open(path, judged)
        _link(source, outside)
        return handle

    monkeypatch.setattr(memory_writer, "_open_judged_existing", open_then_link)

    with pytest.raises(UnsupportedSourceError) as refused:
        append_blocks(source, ["new\n"], judged=judged)

    assert str(refused.value) == _detail(2)
    assert source.read_bytes() == b"x\n"


def test_a_file_the_append_created_and_another_process_linked_is_left_empty(
    tmp_path, outside, monkeypatch
):
    source = tmp_path / "new.md"
    judged = read_for_append(source)
    assert not judged.existed
    real_create = memory_writer._create_judged

    def create_then_link(path):
        handle = real_create(path)
        _link(source, outside)
        return handle

    monkeypatch.setattr(memory_writer, "_create_judged", create_then_link)

    with pytest.raises(UnsupportedSourceError) as refused:
        append_blocks(source, ["new\n"], judged=judged)

    assert str(refused.value) == _detail(2)
    assert source.read_bytes() == b""


def _rewrites(source: Path):
    """Each rewrite of span 1-3 (``## A`` and its body), with the hashes it is checked against."""
    lines = source.read_text(encoding="utf-8").splitlines()
    body = chunk_source_text(lines, 1, 3)
    span = source_span_hash(lines, 1, 3)
    return {
        "replace_lines": lambda: replace_lines(
            source, 1, 3, "## A\n\nEdited.", expected_source_span_hash=span
        ),
        "remove_lines": lambda: remove_lines(source, 1, 3, expected_source_span_hash=span),
        "replace_chunk_body": lambda: replace_chunk_body(
            source,
            1,
            3,
            "## A\n\nEdited.",
            base=SourceBase(source_text_hash(body)),
            expected_source_span_hash=span,
        ),
    }


@pytest.mark.parametrize("rewrite", ["replace_lines", "remove_lines", "replace_chunk_body"])
def test_a_rewrite_of_a_hard_linked_file_writes_nothing(tmp_path, outside, rewrite):
    source = tmp_path / "a.md"
    source.write_text(THREE, encoding="utf-8")
    second = _link(source, outside)
    before = source.read_bytes()

    with pytest.raises(UnsupportedSourceError) as refused:
        _rewrites(source)[rewrite]()

    assert str(refused.value) == _detail(2)
    assert source.read_bytes() == second.read_bytes() == before


@pytest.mark.parametrize("rewrite", ["replace_lines", "remove_lines", "replace_chunk_body"])
def test_a_rewrite_decides_on_its_own_descriptor(tmp_path, outside, monkeypatch, rewrite):
    source = tmp_path / "a.md"
    source.write_text(THREE, encoding="utf-8")
    before = source.read_bytes()
    run = _rewrites(source)[rewrite]
    real_open = memory_writer._open_existing

    def open_then_link(path, mode, **kwargs):
        handle = real_open(path, mode, **kwargs)
        _link(source, outside)
        return handle

    monkeypatch.setattr(memory_writer, "_open_existing", open_then_link)

    with pytest.raises(UnsupportedSourceError) as refused:
        run()

    assert str(refused.value) == _detail(2)
    assert source.read_bytes() == before


def test_a_file_with_one_name_is_still_written(tmp_path, outside):
    """Control: a link that is gone again leaves one name, and the writers write."""
    source = tmp_path / "a.md"
    source.write_text(THREE, encoding="utf-8")
    _link(source, outside).unlink()

    append_blocks(source, ["new\n"], judged=read_for_append(source))
    _rewrites(source)["replace_lines"]()

    text = source.read_text(encoding="utf-8")
    assert text.endswith("new\n") and "Edited." in text


def test_the_refusals_are_the_ones_the_handlers_catch():
    from memtomem.source_provenance import (
        AppendHardLinkedError,
        AppendRefusedError,
        AppendTooLargeError,
        RewriteHardLinkedError,
        RewriteRefusedError,
        RewriteTooLargeError,
        hard_linked_source_detail,
    )

    assert issubclass(AppendHardLinkedError, AppendRefusedError)
    assert issubclass(AppendTooLargeError, AppendRefusedError)
    assert issubclass(RewriteHardLinkedError, RewriteRefusedError)
    assert issubclass(RewriteTooLargeError, RewriteRefusedError)
    assert issubclass(AppendRefusedError, UnsupportedSourceError)
    assert issubclass(RewriteRefusedError, UnsupportedSourceError)
    assert hard_linked_source_detail(3) == _detail(3)


# ── the rollback ─────────────────────────────────────────────────────────


def test_a_rollback_does_not_write_through_a_hard_linked_file(tmp_path, outside):
    """Its truncate-then-write can be read half done through the other name."""
    source = tmp_path / "a.md"
    source.write_bytes(b"before\n")
    pre_image = read_pre_image(source)
    source.write_bytes(b"after\n")
    second = _link(source, outside)

    outcome = restore_pre_image_quietly(source, pre_image)

    assert outcome is RestoreOutcome.failed
    assert source.read_bytes() == second.read_bytes() == b"after\n"


def test_a_rollback_decides_on_its_own_descriptor(tmp_path, outside, monkeypatch, caplog):
    """The second name appears after the restore opened the file, before it writes."""
    source = tmp_path / "a.md"
    source.write_bytes(b"before\n")
    pre_image = read_pre_image(source)
    source.write_bytes(b"after\n")
    links: list[Path] = []

    def open_then_link(path, mode):
        handle = open(path, mode)
        links.append(_link(source, outside))
        return handle

    monkeypatch.setattr(memory_writer, "open", open_then_link, raising=False)

    with caplog.at_level("WARNING", logger=memory_writer.__name__):
        outcome = restore_pre_image_quietly(source, pre_image)

    assert outcome is RestoreOutcome.failed
    assert len(links) == 1
    assert source.read_bytes() == links[0].read_bytes() == b"after\n"
    assert "2 hard-linked names" in caplog.text


def test_a_rollback_of_a_file_with_one_name_still_restores(tmp_path):
    source = tmp_path / "a.md"
    source.write_bytes(b"before\n")
    pre_image = read_pre_image(source)
    source.write_bytes(b"after\n")

    assert restore_pre_image_quietly(source, pre_image) is RestoreOutcome.restored
    assert source.read_bytes() == b"before\n"


async def test_an_edit_that_fails_before_its_write_does_not_roll_back_a_hard_linked_file(
    bm25_only_components, outside, monkeypatch
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    _link(source, outside)
    before = source.read_bytes()
    restore = memory_writer.restore_pre_image_quietly
    outcomes: list[RestoreOutcome] = []

    def recorded(path, pre_image):
        outcomes.append(restore(path, pre_image))
        return outcomes[-1]

    def no_descriptors(*_args, **_kwargs):
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(memory_crud, "restore_pre_image_quietly", recorded)
    monkeypatch.setattr(memory_writer, "_open_existing", no_descriptors)
    ctx = StubCtx(AppContext.from_components(comp))

    result = await memory_crud.mem_edit(str(a.id), surfaces.NEW_BODY, ctx=ctx)

    assert result.startswith("Error: edit failed and the rollback failed too"), result
    assert outcomes == [RestoreOutcome.failed]
    assert source.read_bytes() == before


# ── every appender ───────────────────────────────────────────────────────


@pytest.mark.parametrize("surface", SURFACES)
async def test_every_appender_refuses_a_hard_linked_source(
    day_file,  # noqa: F811
    outside,
    monkeypatch,
    capsys,
    surface,
):
    comp, _mem_dir, source = day_file
    second = _link(source, outside)
    before = source.read_bytes()
    index, invalidated = _quiet(monkeypatch, comp)

    result = await _append(surface, comp, monkeypatch, capsys, "")

    _refusal(surface, result, _detail(2))
    assert source.read_bytes() == second.read_bytes() == before
    assert _ledger(comp) == []
    assert _holds(comp) == {}
    index.assert_not_called()
    assert invalidated == []


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add"])
async def test_a_hard_linked_source_releases_the_claim_it_took(
    day_file,  # noqa: F811
    outside,
    monkeypatch,
    surface,
):
    comp, _mem_dir, source = day_file
    second = _link(source, outside)
    claim = _spy_claim(monkeypatch, comp)

    refused = await _mcp(surface, comp, "k-linked")

    assert refused == f"Error: {_detail(2)}", refused
    claim.assert_awaited_once()
    assert _ledger(comp) == []

    second.unlink()
    retried = await _mcp(surface, comp, "k-linked")

    assert not retried.startswith("Error"), retried
    assert "NEW ENTRY" in source.read_text(encoding="utf-8")


async def test_web_scratch_promote_refuses_a_hard_linked_source(
    day_file,  # noqa: F811
    outside,
    monkeypatch,
):
    comp, _mem_dir, source = day_file
    _link(source, outside)
    before = source.read_bytes()
    await comp.storage.scratch_set("note", "zqpromoted")
    index, invalidated = _quiet(monkeypatch, comp)

    async with _web_client(comp) as client:
        resp = await client.post("/api/scratch/note/promote", json={})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == _detail(2), resp.text
    assert source.read_bytes() == before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
    entry = await comp.storage.scratch_get("note")
    assert entry is not None and entry["promoted"] is False, entry


async def test_review_approve_refuses_a_hard_linked_source(
    day_file,  # noqa: F811
    outside,
    monkeypatch,
):
    import click

    from memtomem.cli.review_cmd import _decide
    from memtomem.formation import propose_memory_candidate

    comp, _mem_dir, source = day_file
    _patch_cli_components(monkeypatch, comp)
    _link(source, outside)
    before = source.read_bytes()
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

    assert refused.value.message == _detail(2)
    assert source.read_bytes() == before
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}
    after = await comp.storage.get_memory_candidate(candidate["id"])
    assert after is not None and after["status"] == "pending", after


async def test_agent_share_refuses_a_copy_another_process_linked(
    day_file,  # noqa: F811
    outside,
    monkeypatch,
):
    from memtomem.cli.agent_cmd import _run_share
    from test_excluded_target_writes import _cli

    comp, _mem_dir, source = day_file
    (chunk,) = await comp.storage.list_chunks_by_source(source)
    _patch_cli_components(monkeypatch, comp)
    created: list[Path] = []
    real_create = memory_writer._create_judged

    def create_then_link(path):
        handle = real_create(path)
        created.append(path)
        _link(path, outside)
        return handle

    monkeypatch.setattr(memory_writer, "_create_judged", create_then_link)
    index, invalidated = _quiet(monkeypatch, comp)

    result = await _cli(_run_share(str(chunk.id), "shared", False))

    assert result == _detail(2), result
    assert len(created) == 1 and created[0].read_bytes() == b""
    index.assert_not_called()
    assert invalidated == []
    assert _holds(comp) == {}


# ── every rewrite ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("surface", "op"), [(s, o) for s in surfaces.SURFACES for o in surfaces.OPS]
)
async def test_every_rewrite_refuses_a_hard_linked_source(
    bm25_only_components, spies, outside, surface, op
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    rows = sorted(c.content for c in await surfaces._chunks(comp, source))
    holds = _holds(comp)
    second = _link(source, outside)
    before = source.read_bytes()
    spies[0].reset_mock()

    ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert (ok, refusal) == (False, _detail(2)), raw
    assert source.read_bytes() == second.read_bytes() == before
    assert sorted(c.content for c in await surfaces._chunks(comp, source)) == rows
    assert _holds(comp) == holds
    surfaces._assert_untouched(spies)
