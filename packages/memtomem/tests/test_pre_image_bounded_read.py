"""A source's bytes are read before a memory write without waiting and within a limit (#3805).

``read_pre_image`` runs while its caller holds the source's locks. A blocking
open of a named pipe put at the path waited for a writer that never comes, and
every later write to that source waited behind it. A file past the size the
indexer stops at was read whole, rewritten, and then skipped by the re-index,
so the write was reported while the old chunks stayed.

A regressed read never returns, so the pipe tests start a thread that keeps
opening the pipe for writing until the test ends: a blocked reader is released
and the test fails on the recorded rescue instead of hanging the run.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from pathlib import Path

import pytest

import test_line_break_refusal as surfaces
from helpers import StubCtx
from memtomem.indexing import engine
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.source_provenance import (
    SOURCE_MISSING_DETAIL,
    SOURCE_NOT_REGULAR_DETAIL,
    SOURCE_READ_ONLY_DETAIL,
    UnsupportedSourceError,
    source_too_large_detail,
)
from memtomem.tools import memory_mutation, memory_writer
from memtomem.tools.memory_writer import read_for_append, read_pre_image
from memtomem.web.routes import chunks as chunk_routes
from test_excluded_target_writes import _web_client

THREE = surfaces.THREE
# Witnesses that a refusal restored, re-indexed and invalidated nothing.
spies = surfaces.spies
EVERY_REWRITE = [(s, o) for s in surfaces.SURFACES for o in surfaces.OPS]
needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")


@contextlib.contextmanager
def _release_a_blocked_reader(fifo: Path):
    """Keep opening *fifo* for writing until the block exits; yields the opens that succeeded.

    Without a reader the open fails (``ENXIO``), so a reader that did not wait
    leaves the list empty. Start it once the pipe is in place, around the read
    alone: a slow machine then spends none of the grace second on other work.
    """
    stop = threading.Event()
    rescues: list[int] = []

    def run() -> None:
        if stop.wait(1):
            return
        while not stop.is_set():
            try:
                fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                pass
            else:
                rescues.append(fd)
                os.close(fd)
            stop.wait(0.05)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield rescues
    finally:
        stop.set()
        thread.join(5)


def _before_the_rewrite_read(monkeypatch, act) -> tuple[list[Path], list[int]]:
    """Run *act(path)* right before a rewrite's pre-image read.

    Returns the reads it saw, and the rescues a pipe put there needed.

    After every gate, and after the ``stat`` the two deletes make, so the read
    itself is what meets the change.
    """
    reads, rescued, read = _read_after(act, memory_writer.read_bound_pre_image)
    for module in (memory_crud, memory_mutation, chunk_routes):
        monkeypatch.setattr(module, "read_bound_pre_image", read)
    return reads, rescued


def _read_after(act, real):
    """``(reads, rescues, read)``: the reader *real* (a rewrite's or an append's), *act(path)* first.

    Passed in rather than looked up, so a rewrite test runs the rewrite's own
    reader and cannot pass by raising out of another one (#3806).
    """
    reads: list[Path] = []
    rescued: list[int] = []

    def read(path: Path, **kwargs):
        reads.append(path)
        act(path)
        if act is not _put_fifo:
            return real(path, **kwargs)
        try:
            with _release_a_blocked_reader(path) as rescues:
                return real(path, **kwargs)
        finally:
            rescued.extend(rescues)

    return reads, rescued, read


def _put_fifo(path: Path) -> None:
    path.unlink(missing_ok=True)
    os.mkfifo(path)


async def _rows(comp, source):
    return [(c.id, c.content, c.metadata.start_line) for c in await surfaces._chunks(comp, source)]


# ── the reader ───────────────────────────────────────────────────────────


def test_the_refusals_name_a_repair_every_caller_can_take():
    """Written out, not built from the constants: the wording is the contract.

    No "remove what is there": a rewrite retried after that meets a missing
    source, and a delete removes only the index row.
    """
    assert SOURCE_NOT_REGULAR_DETAIL == (
        "source_not_regular: the source's path holds something other than a regular file (a "
        "named pipe or a device), so it was neither read nor written. Put a regular file at "
        "that path (the original, if there was one), then retry."
    )
    assert source_too_large_detail(10 * 1024 * 1024) == (
        "source_too_large: the source file is larger than the indexer reads (max 10 MB), so it "
        "cannot be rewritten from here and was left as it is. Split the file, reindex the "
        "parts, then find the entry again."
    )


@needs_fifo
@pytest.mark.parametrize("read", [read_pre_image, read_for_append])
def test_a_fifo_is_refused_without_waiting(tmp_path, read):
    fifo = tmp_path / "a.md"
    os.mkfifo(fifo)

    with _release_a_blocked_reader(fifo) as rescues:
        with pytest.raises(UnsupportedSourceError) as refused:
            read(fifo)

    assert rescues == []
    assert str(refused.value) == SOURCE_NOT_REGULAR_DETAIL


def test_a_file_at_the_limit_is_read(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 64)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)

    info = source.stat()
    pre = read_pre_image(source)

    assert pre.data == b"x" * 64
    assert pre.identity == (None if info.st_ino == 0 else (info.st_dev, info.st_ino))


class _CountingReads:
    """The opened handle, recording what is read through it."""

    def __init__(self, handle, sizes: list[int]):
        self._handle, self._sizes = handle, sizes

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._handle.close()

    def fileno(self):
        return self._handle.fileno()

    def read(self, size=-1):
        self._sizes.append(size)
        return self._handle.read(size)


def _count_reads(monkeypatch) -> list[int]:
    sizes: list[int] = []
    real_open = open

    def counted(*args, **kwargs):
        return _CountingReads(real_open(*args, **kwargs), sizes)

    monkeypatch.setattr(memory_writer, "open", counted, raising=False)
    return sizes


def test_a_file_past_the_limit_is_refused_unread(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 65)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)
    sizes = _count_reads(monkeypatch)

    with pytest.raises(UnsupportedSourceError) as refused:
        read_pre_image(source)

    assert str(refused.value) == source_too_large_detail(64)
    assert sizes == []


def test_a_file_that_grows_after_the_size_check_is_refused_from_the_bytes_read(
    tmp_path, monkeypatch
):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 64)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)
    sizes = _count_reads(monkeypatch)
    real_fstat = os.fstat

    def grown_after(fd):
        info = real_fstat(fd)
        with open(source, "ab") as fh:
            fh.write(b"y" * 1000)
        return info

    monkeypatch.setattr(memory_writer.os, "fstat", grown_after)

    with pytest.raises(UnsupportedSourceError) as refused:
        read_pre_image(source)

    assert str(refused.value) == source_too_large_detail(64)
    assert sizes == [65]


def test_an_append_read_has_no_size_limit(tmp_path, monkeypatch):
    """The privacy preflight judges the whole file, and its refusal holds the source.

    The append refuses a source past the limit at its own open instead
    (``test_append_size_limit.py``, #3916).
    """
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 65)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)

    assert read_for_append(source).data == b"x" * 65


def test_a_missing_file_keeps_its_own_error(tmp_path):
    """The rewrites answer a missing source differently (#2833), and an append creates it."""
    with pytest.raises(FileNotFoundError):
        read_pre_image(tmp_path / "a.md")
    assert not read_for_append(tmp_path / "a.md").existed


@pytest.mark.requires_symlinks
def test_a_symlinked_source_is_read_through(tmp_path):
    target = tmp_path / "target.md"
    target.write_bytes(b"text\n")
    link = tmp_path / "a.md"
    link.symlink_to(target)

    info = target.stat()
    pre = read_pre_image(link)

    assert pre.data == b"text\n"
    assert pre.identity == (None if info.st_ino == 0 else (info.st_dev, info.st_ino))


# ── the rewrites ─────────────────────────────────────────────────────────


@needs_fifo
@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "op"), EVERY_REWRITE)
async def test_a_source_replaced_by_a_fifo_is_refused(
    bm25_only_components, monkeypatch, surface, op
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    rows = await _rows(comp, source)

    with monkeypatch.context() as m:
        reads, rescues = _before_the_rewrite_read(m, _put_fifo)
        ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert len(reads) == 1
    assert rescues == []
    assert (ok, refusal) == (False, SOURCE_NOT_REGULAR_DETAIL), raw
    assert await _rows(comp, source) == rows

    # The refusal's own repair works, so the source's locks were let go.
    source.unlink()
    source.write_text(THREE, encoding="utf-8")
    ok, _refusal, raw = await surfaces._run(comp, surface, op, a.id)
    assert ok, raw


@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "op"), EVERY_REWRITE)
async def test_a_source_grown_past_the_limit_is_refused(
    bm25_only_components, monkeypatch, surface, op
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    rows = await _rows(comp, source)
    limit = source.stat().st_size
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", limit)
    with source.open("a", encoding="utf-8") as fh:
        fh.write("\n## D\n\nBody of D.\n")
    before = source.read_bytes()

    ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert (ok, refusal) == (False, source_too_large_detail(limit)), raw
    assert source.read_bytes() == before
    assert await _rows(comp, source) == rows


@needs_fifo
@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "op"), EVERY_REWRITE)
async def test_a_chunk_stored_read_only_keeps_its_own_refusal(
    bm25_only_components, monkeypatch, surface, op
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._indexed_with_separator(comp, mem_dir)
    a = await surfaces._chunk(comp, source, "## A")
    reads, rescues = _before_the_rewrite_read(monkeypatch, _put_fifo)

    ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert len(reads) == 1
    assert rescues == []
    assert (ok, refusal) == (False, SOURCE_READ_ONLY_DETAIL), raw


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(("surface", "op"), [("mcp", "edit"), ("mcp", "delete"), ("web", "edit")])
async def test_a_source_gone_at_the_read_is_still_answered_as_missing(
    bm25_only_components, monkeypatch, surface, op, read_only
):
    """Ahead of both refusals above, whether or not the chunk is stored read-only."""
    comp, mem_dir = bm25_only_components
    if read_only:
        source = await surfaces._indexed_with_separator(comp, mem_dir)
    else:
        source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    reads, _rescues = _before_the_rewrite_read(monkeypatch, Path.unlink)

    ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert len(reads) == 1
    assert (ok, refusal) == (False, SOURCE_MISSING_DETAIL), raw


# ── the appends ──────────────────────────────────────────────────────────


async def _append(comp, caller: str, source: Path):
    """``(status or None, text)`` of one append through *caller*."""
    if caller.startswith("web"):
        async with _web_client(comp) as client:
            if caller == "web_add":
                resp = await client.post("/api/add", json={"content": "New.", "file": source.name})
            else:
                await comp.storage.scratch_set("note", "New.")
                resp = await client.post("/api/scratch/note/promote", json={})
        return resp.status_code, resp.json().get("detail")
    ctx = StubCtx(AppContext.from_components(comp))
    if caller == "mem_add":
        return None, await memory_crud.mem_add("New.", file=str(source), ctx=ctx)
    if caller == "mem_batch_add":
        entries = [{"key": "k", "value": "New."}]
        return None, await memory_crud.mem_batch_add(entries, file=str(source), ctx=ctx)
    from memtomem.server.tools.scratch import mem_scratch_promote

    await comp.storage.scratch_set("note", "New.")
    return None, await mem_scratch_promote(key="note", ctx=ctx)


@needs_fifo
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller", ["mem_add", "mem_batch_add", "mcp_promote", "web_add", "web_promote"]
)
async def test_an_append_to_a_fifo_is_refused(bm25_only_components, monkeypatch, caller):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir.resolve(), THREE)
    rows = await _rows(comp, source)
    # The append's own reader (#2819: bound to the path, no longer ``read_pre_image``).
    reads, rescued, read = _read_after(_put_fifo, memory_writer.read_for_append)
    monkeypatch.setattr(memory_writer, "read_for_append", read)

    status, text = await _append(comp, caller, source)

    assert len(reads) == 1
    assert rescued == []
    if status is None:
        assert text.endswith(f"Error: {SOURCE_NOT_REGULAR_DETAIL}"), text
    else:
        assert (status, text) == (409, SOURCE_NOT_REGULAR_DETAIL)
    assert await _rows(comp, source) == rows
    if caller.endswith("promote"):
        # The promotion's day file is the one that was read; the entry stays unpromoted.
        assert reads[0] != source
        assert (await comp.storage.scratch_get("note"))["promoted"] is False
    else:
        assert reads[0] == source


# ── the rewrite's own read and its result (#3843) ────────────────────────

# Written out, not built from the helper: the wording is the contract.
_RESULT_TOO_LARGE = (
    "source_too_large: this change would make the source file larger than the indexer reads "
    "(max 0 MB), so nothing was written. A shorter change can be made; to add more, split the "
    "file first and reindex the parts."
)


def _grow_after_the_rewrite_fstat(monkeypatch, source: Path, extra: bytes) -> list[int]:
    """Append *extra* to *source* right after the rewrite's own ``fstat`` of its descriptor.

    Only the call made from ``_rewrite_in_place`` triggers it, once: the
    pre-image read before it and every other ``fstat`` pass through. Returns
    the call count, so a test can tell the hook was reached.
    """
    real_fstat = os.fstat
    fired: list[int] = []

    def fstat(fd):
        info = real_fstat(fd)
        if not fired and sys._getframe(1).f_code.co_name == "_rewrite_in_place":
            fired.append(fd)
            with open(source, "ab") as fh:
                fh.write(extra)
        return info

    monkeypatch.setattr(memory_writer.os, "fstat", fstat)
    return fired


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", surfaces.SURFACES)
async def test_an_edit_whose_result_crosses_the_limit_writes_nothing(
    bm25_only_components, spies, monkeypatch, surface
):
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    rows = await _rows(comp, source)
    before = source.read_bytes()
    # The source fits exactly; the edit replaces "Body of A." with a longer body.
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", len(before))
    spies[0].reset_mock()

    ok, refusal, raw = await surfaces._run(comp, surface, "edit", a.id)

    assert (ok, refusal) == (False, _RESULT_TOO_LARGE), raw
    assert source.read_bytes() == before
    assert await _rows(comp, source) == rows
    surfaces._assert_untouched(spies)


@pytest.mark.asyncio
@pytest.mark.parametrize(("surface", "op"), EVERY_REWRITE)
async def test_a_source_grown_after_the_rewrite_opened_it_is_refused_and_kept(
    bm25_only_components, spies, monkeypatch, surface, op
):
    """The pre-image fit; another writer then grows the same file past the limit."""
    comp, mem_dir = bm25_only_components
    source = await surfaces._write_and_index(comp, mem_dir, THREE)
    a = await surfaces._chunk(comp, source, "## A")
    rows = await _rows(comp, source)
    before = source.read_bytes()
    limit = len(before) + 16
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", limit)
    extra = b"\nappended by another writer " + b"x" * 64 + b"\n"
    fired = _grow_after_the_rewrite_fstat(monkeypatch, source, extra)
    spies[0].reset_mock()

    ok, refusal, raw = await surfaces._run(comp, surface, op, a.id)

    assert fired, "the rewrite never reached its own fstat"
    assert (ok, refusal) == (False, source_too_large_detail(limit)), raw
    # Not restored over: the other writer's bytes are still there.
    assert source.read_bytes() == before + extra
    assert await _rows(comp, source) == rows
    surfaces._assert_untouched(spies)


class _CountedText:
    """A text handle whose binary reads are recorded."""

    def __init__(self, handle, sizes: list[int]):
        self._handle, self._sizes = handle, sizes

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._handle.close()

    @property
    def buffer(self):
        handle, sizes = self._handle, self._sizes

        class _Buffer:
            def read(self, size=-1):
                sizes.append(size)
                return handle.buffer.read(size)

        return _Buffer()

    def read(self, size=-1):
        self._sizes.append(("text", size))
        return self._handle.read(size)


def _count_rewrite_reads(monkeypatch) -> list:
    sizes: list = []
    real = memory_writer._open_existing

    def counted(*args, **kwargs):
        return _CountedText(real(*args, **kwargs), sizes)

    monkeypatch.setattr(memory_writer, "_open_existing", counted)
    return sizes


def _never_called(calls: list[str]):
    def edit(text: str) -> str:
        calls.append(text)
        return text

    return edit


def test_a_rewrite_of_an_oversized_file_reads_nothing(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 65)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)
    sizes = _count_rewrite_reads(monkeypatch)
    calls: list[str] = []

    with pytest.raises(UnsupportedSourceError) as refused:
        memory_writer._rewrite_in_place(source, None, _never_called(calls))

    assert str(refused.value) == source_too_large_detail(64)
    assert sizes == []
    assert calls == []
    assert source.read_bytes() == b"x" * 65


def test_a_rewrite_reads_one_byte_past_the_limit_and_no_more(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_bytes(b"x" * 64)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 64)
    sizes = _count_rewrite_reads(monkeypatch)
    fired = _grow_after_the_rewrite_fstat(monkeypatch, source, b"y" * 1000)
    calls: list[str] = []

    with pytest.raises(UnsupportedSourceError) as refused:
        memory_writer._rewrite_in_place(source, None, _never_called(calls))

    assert fired
    assert str(refused.value) == source_too_large_detail(64)
    assert sizes == [65]
    assert calls == []
    assert source.read_bytes() == b"x" * 64 + b"y" * 1000


_MULTI = "# 제목\n\n본문 한 줄.\nsecond line\n"


def _on_disk_size(tmp_path, text: str) -> int:
    """How many bytes *text* takes once a text-mode write puts it on this platform's disk."""
    probe = tmp_path / "probe.md"
    with open(probe, "w", encoding="utf-8") as fh:
        fh.write(text)
    return len(probe.read_bytes())


def test_a_result_exactly_at_the_limit_is_written(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_text("# 제목\n", encoding="utf-8")
    limit = _on_disk_size(tmp_path, _MULTI)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", limit)

    memory_writer._rewrite_in_place(source, None, lambda text: _MULTI)

    assert len(source.read_bytes()) == limit


def test_a_result_one_byte_past_the_limit_is_refused(tmp_path, monkeypatch):
    source = tmp_path / "a.md"
    source.write_text("# 제목\n", encoding="utf-8")
    before = source.read_bytes()
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", _on_disk_size(tmp_path, _MULTI))

    with pytest.raises(UnsupportedSourceError) as refused:
        memory_writer._rewrite_in_place(source, None, lambda text: _MULTI + "x")

    assert str(refused.value) == _RESULT_TOO_LARGE
    assert source.read_bytes() == before


@pytest.mark.parametrize(
    ("text", "crlf", "size"),
    [("a\nb\n", False, 4), ("a\nb\n", True, 6), ("가\n", False, 4), ("가\n", True, 5)],
)
def test_the_written_size_counts_bytes_and_newline_translation(text, crlf, size):
    assert memory_writer._written_size(text, crlf=crlf) == size
