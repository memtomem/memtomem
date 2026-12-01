"""The two routes that serve a source's raw text read only a bounded regular file.

``GET /api/sources/content`` and ``GET /api/chunks/{id}/source`` read the file
behind an indexed source after ``resolve_readable_source`` passed it. With
``Path.read_text`` a named pipe at that path waited for a writer forever (on the
event loop, for the preview), and a file that grew after the resolver's
``stat`` was read whole (#3800).

A regressed read blocks the loop that would run any ``asyncio`` timeout, so the
pipe tests start a thread that keeps opening the pipe for writing until the test
ends: a reader blocked in ``open`` is released and gets EOF, and the test fails
on the answer instead of hanging the run.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import threading
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.tools.memory_writer import chunk_source_text
from memtomem.web.routes import sources as sources_routes
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured
from memtomem.web.routes.sources import MAX_SOURCE_READ_BYTES

MISSING = (404, "Source file not found on disk.")
NOTE = "# Note\n\nfirst line\n\n## Second\n\nsecond body\n"

needs_fifo = pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")


def _client(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.state.project_root = None
    app.dependency_overrides[require_configured] = lambda: None
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _index(comp, source: Path, data: bytes):
    source.write_bytes(data)
    stats = await comp.index_engine.index_file(source, ingress_guarded=True)
    assert not stats.errors
    chunks = await comp.storage.list_chunks_by_source(source)
    assert chunks
    return sorted(chunks, key=lambda c: c.metadata.start_line)


async def _content(comp, source: Path):
    async with _client(comp) as c:
        return await c.get("/api/sources/content", params={"path": str(source)})


async def _chunk_source(comp, chunk):
    async with _client(comp) as c:
        return await c.get(f"/api/chunks/{chunk.id}/source")


async def _get(comp, route, source, chunk):
    return await (_content(comp, source) if route == "content" else _chunk_source(comp, chunk))


def _answer(resp):
    return resp.status_code, resp.json().get("detail")


@contextlib.contextmanager
def _release_a_blocked_reader(fifo: Path):
    """Open *fifo* for writing, again and again, until the block exits.

    Without a reader the non-blocking open fails (``ENXIO``) and is retried, so a
    working route is never fed; a regressed one blocked in ``open`` is released.
    Yields the list of successful opens: a route that never opened the pipe for
    reading leaves it empty, so a test asserts no rescue was needed, not only the
    answer a rescued read could still give.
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


def _swap_after_resolve(monkeypatch, replace) -> None:
    """Run *replace(path)* once the resolver has passed *path*."""
    real = sources_routes.resolve_readable_source

    async def resolve(storage, path):
        resolved = await real(storage, path)
        replace(resolved)
        return resolved

    monkeypatch.setattr(sources_routes, "resolve_readable_source", resolve)


# ---------------------------------------------------------------------------
# A named pipe at the source's path
# ---------------------------------------------------------------------------


@needs_fifo
@pytest.mark.parametrize("route", ["content", "chunk"])
async def test_a_pipe_at_the_source_answers_as_a_missing_file(bm25_only_components, route):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunks = await _index(comp, source, NOTE.encode())
    source.unlink()
    os.mkfifo(source)

    with _release_a_blocked_reader(source) as rescues:
        resp = await _get(comp, route, source, chunks[0])

    assert _answer(resp) == MISSING
    assert rescues == []


@needs_fifo
@pytest.mark.parametrize("route", ["content", "chunk"])
async def test_a_pipe_swapped_in_after_the_resolver_is_not_read(
    bm25_only_components, monkeypatch, route
):
    """The resolver's checks passed a regular file; the read meets a pipe."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunks = await _index(comp, source, NOTE.encode())

    def to_pipe(path: Path) -> None:
        path.unlink()
        os.mkfifo(path)

    _swap_after_resolve(monkeypatch, to_pipe)
    with _release_a_blocked_reader(source) as rescues:
        resp = await _get(comp, route, source, chunks[0])

    assert _answer(resp) == MISSING
    assert rescues == []


@needs_fifo
async def test_a_pipe_at_a_masked_source_answers_as_a_missing_masked_source(
    bm25_only_components,
):
    """Judged at the existence gate, ahead of the mask gate, as a missing file is."""
    comp, mem_dir = bm25_only_components
    piped, missing = mem_dir / "piped.md", mem_dir / "missing.md"
    await _index(comp, piped, NOTE.encode())
    await _index(comp, missing, NOTE.encode())
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET redaction_count = 1")
    db.commit()
    piped.unlink()
    os.mkfifo(piped)
    missing.unlink()

    with _release_a_blocked_reader(piped) as rescues:
        piped_resp = await _content(comp, piped)
    missing_resp = await _content(comp, missing)

    assert _answer(piped_resp) == _answer(missing_resp) == MISSING
    assert rescues == []


async def test_a_directory_at_the_source_answers_as_a_missing_file(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    await _index(comp, source, NOTE.encode())
    source.unlink()
    source.mkdir()

    assert _answer(await _content(comp, source)) == MISSING


# ---------------------------------------------------------------------------
# The size limit, judged on the bytes read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ["content", "chunk"])
async def test_a_file_grown_past_the_limit_after_the_resolver_is_not_served(
    bm25_only_components, monkeypatch, route
):
    """Grown below the indexed span, so the chunk route's span check still passes."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunks = await _index(comp, source, NOTE.encode())

    def grow(path: Path) -> None:
        with path.open("ab") as fh:
            fh.write(b"x" * MAX_SOURCE_READ_BYTES)

    _swap_after_resolve(monkeypatch, grow)
    resp = await _get(comp, route, source, chunks[0])

    assert source.stat().st_size > MAX_SOURCE_READ_BYTES
    assert _answer(resp) == MISSING


async def test_a_file_of_exactly_the_limit_is_served_whole(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    await _index(comp, source, NOTE.encode())
    data = NOTE.encode() + b"x" * (MAX_SOURCE_READ_BYTES - len(NOTE.encode()))
    source.write_bytes(data)

    resp = await _content(comp, source)

    assert resp.status_code == 200, resp.text
    assert resp.json()["size"] == MAX_SOURCE_READ_BYTES
    assert resp.json()["content"] == data.decode()


async def test_a_file_already_past_the_limit_keeps_its_413(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    await _index(comp, source, NOTE.encode())
    source.write_bytes(b"x" * (MAX_SOURCE_READ_BYTES + 1))

    assert _answer(await _content(comp, source)) == (413, "File too large (max 1 MB).")


# ---------------------------------------------------------------------------
# The text served is the text ``Path.read_text`` gave
# ---------------------------------------------------------------------------

TEXTS = {
    "crlf": NOTE.replace("\n", "\r\n").encode(),
    "lone_cr": NOTE.replace("\n", "\r").encode(),
    "bom": b"\xef\xbb\xbf" + NOTE.encode(),
    "plain": NOTE.encode(),
}


@pytest.mark.parametrize("kind", sorted(TEXTS))
async def test_the_preview_serves_what_read_text_gave(bm25_only_components, kind):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    await _index(comp, source, TEXTS[kind])

    resp = await _content(comp, source)

    assert resp.status_code == 200, resp.text
    assert resp.json()["content"] == source.read_text(encoding="utf-8", errors="replace")
    assert resp.json()["size"] == len(TEXTS[kind])


async def test_the_preview_replaces_invalid_utf8_and_an_empty_file_is_empty(
    bm25_only_components,
):
    comp, mem_dir = bm25_only_components
    bad, empty = mem_dir / "bad.md", mem_dir / "empty.md"
    await _index(comp, bad, NOTE.encode())
    await _index(comp, empty, NOTE.encode())
    bad.write_bytes(NOTE.encode() + b"\xff\xfe tail\n")
    empty.write_bytes(b"")

    bad_resp, empty_resp = await _content(comp, bad), await _content(comp, empty)

    assert bad_resp.status_code == 200, bad_resp.text
    assert bad_resp.json()["content"] == bad.read_text(encoding="utf-8", errors="replace")
    assert (empty_resp.status_code, empty_resp.json()["content"], empty_resp.json()["size"]) == (
        200,
        "",
        0,
    )


@pytest.mark.parametrize("kind", sorted(TEXTS))
async def test_the_chunk_source_is_the_span_of_what_read_text_gave(bm25_only_components, kind):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunks = await _index(comp, source, TEXTS[kind])
    lines = source.read_text(encoding="utf-8").splitlines()

    for chunk in chunks:
        resp = await _chunk_source(comp, chunk)
        assert resp.status_code == 200, resp.text
        meta = chunk.metadata
        assert resp.json()["text"] == chunk_source_text(lines, meta.start_line, meta.end_line)


@pytest.mark.parametrize(
    "replacement",
    [
        pytest.param(NOTE.encode() + b"\xff\xfe tail\n", id="invalid_utf8_after_the_span"),
        pytest.param(b"", id="emptied"),
    ],
)
async def test_the_chunk_source_keeps_its_stale_answer(bm25_only_components, replacement):
    """Strict decode: invalid UTF-8 anywhere is the stale-provenance 409, as before."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunks = await _index(comp, source, NOTE.encode())
    source.write_bytes(replacement)

    resp = await _chunk_source(comp, chunks[0])

    assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# Gone between the resolver's existence gate and its size check
# ---------------------------------------------------------------------------


def _vanish(path: Path) -> None:
    path.unlink()


def _parent_becomes_a_file(path: Path) -> None:
    shutil.rmtree(path.parent)
    path.parent.write_text("not a directory\n", encoding="utf-8")


@pytest.mark.parametrize("change", [_vanish, _parent_becomes_a_file], ids=["unlinked", "parent"])
async def test_a_source_gone_before_the_size_check_answers_as_missing(
    bm25_only_components, monkeypatch, change
):
    """The mask gate's query sits between ``is_file()`` and the final ``stat()``."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "sub" / "note.md"
    source.parent.mkdir()
    await _index(comp, source, NOTE.encode())
    real = comp.storage.source_has_redacted_chunks

    async def masked(path):
        answer = await real(path)
        change(source)
        return answer

    monkeypatch.setattr(comp.storage, "source_has_redacted_chunks", masked)

    assert _answer(await _content(comp, source)) == MISSING
