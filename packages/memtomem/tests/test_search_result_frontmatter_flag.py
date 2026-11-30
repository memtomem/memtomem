"""Search results say whether their content opens with the file's frontmatter (#3092).

The result snippet starts at a note's body when its chunk opens with the file's
YAML frontmatter. Content alone cannot say so (``topic_kv`` in the shared
fixture stores the same shape as a real block), so ``GET /api/search`` and
``GET /api/chunks/{id}/similar`` carry the answer ``GET /api/chunks/{id}/frontmatter``
gives, as ``leading_frontmatter`` on each result. Every chunk here comes from
``IndexEngine.index_file``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.models import Chunk, ChunkMetadata, NamespaceFilter
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured
from memtomem.web.routes import sources as sources_routes

BASIC = "---\ntags: [alpha]\nowner: zqxvteam\n---\n\n# Cache policy\n\nRedis LRU eviction.\n"
_VECTOR = [0.1] * 1024

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "tests-js/fixtures/frontmatter-indexed.json").read_text(
        encoding="utf-8"
    )
)
CASES = {entry["name"]: entry for entry in FIXTURE}


async def _index(comp, directory, data: bytes, name="note.md"):
    source = directory / name
    source.write_bytes(data)
    stats = await comp.index_engine.index_file(source, ingress_guarded=True)
    assert not stats.errors
    chunks = await comp.storage.list_chunks_by_source(source)
    assert chunks
    return source, min(chunks, key=lambda c: c.metadata.start_line)


def _web_app(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config", "embedder"):
        setattr(app.state, name, getattr(comp, name))
    app.dependency_overrides[require_configured] = lambda: None
    return app


async def _get(comp, url, **params):
    async with AsyncClient(transport=ASGITransport(app=_web_app(comp)), base_url="http://t") as c:
        resp = await c.get(url, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _flag_of(body, chunk_id):
    hits = [r for r in body["results"] if r["chunk"]["id"] == str(chunk_id)]
    # Present first: a missing result must not pass as "no flag".
    assert len(hits) == 1, [r["chunk"]["id"] for r in body["results"]]
    return hits[0]["leading_frontmatter"]


@pytest.mark.parametrize("name", sorted(CASES))
async def test_search_flag_matches_the_id_route(bm25_only_components, name):
    comp, directory = bm25_only_components
    entry = CASES[name]
    source, chunk = await _index(comp, directory, entry["file"].encode("utf-8"))
    assert chunk.content == entry["content"]

    body = await _get(comp, "/api/search", source_exact=str(source), top_k=10)
    by_id = await _get(comp, f"/api/chunks/{chunk.id}/frontmatter")

    assert _flag_of(body, chunk.id) is entry["leading"]
    assert by_id["leading"] is entry["leading"]


@pytest.mark.parametrize("name", ["basic", "topic_kv"])
async def test_similar_flag_matches_the_id_route(bm25_only_components, name):
    comp, directory = bm25_only_components
    entry = CASES[name]
    source, chunk = await _index(comp, directory, entry["file"].encode("utf-8"))
    # Dense search is off in this stack: give the indexed row and an anchor the
    # same stored vector so the row is the anchor's neighbour.
    await comp.storage.upsert_chunks([dataclasses.replace(chunk, embedding=list(_VECTOR))])
    anchor = Chunk(
        content="anchor text",
        metadata=ChunkMetadata(source_file=directory / "anchor.md", start_line=1),
        content_hash=f"hash-{uuid4().hex}",
        embedding=list(_VECTOR),
    )
    await comp.storage.upsert_chunks([anchor])

    body = await _get(comp, f"/api/chunks/{anchor.id}/similar", top_k=5)

    assert _flag_of(body, chunk.id) is entry["leading"]


async def test_similar_ranks_stay_the_dense_positions(bm25_only_components):
    comp, directory = bm25_only_components
    rows = [
        Chunk(
            content=f"neighbour {n}",
            metadata=ChunkMetadata(source_file=directory / f"r{n}.md", start_line=1),
            content_hash=f"hash-{uuid4().hex}",
            embedding=list(_VECTOR),
        )
        for n in range(4)
    ]
    await comp.storage.upsert_chunks(rows)
    ns_filter = NamespaceFilter.parse(
        None, system_prefixes=tuple(comp.config.search.system_namespace_prefixes)
    )
    raw = await comp.storage.dense_search(
        list(_VECTOR), top_k=4, namespace_filter=ns_filter, project_context_root=None
    )
    assert len(raw) == 4
    # The anchor is the dense pass's first row, so renumbering after dropping it
    # would shift every neighbour's rank.
    anchor = raw[0].chunk
    expected = [(str(r.chunk.id), i + 1) for i, r in enumerate(raw)][1:]

    body = await _get(comp, f"/api/chunks/{anchor.id}/similar", top_k=3)

    assert [(r["chunk"]["id"], r["rank"]) for r in body["results"]] == expected


async def test_a_cross_project_search_hit_is_false_and_never_read(
    bm25_only_components, monkeypatch
):
    """``scope=project_shared`` from outside a project returns rows its id route would not."""
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    chunk.metadata = dataclasses.replace(
        chunk.metadata, scope="project_shared", project_root=directory / "other-project"
    )
    await comp.storage.upsert_chunks([chunk])
    calls = _spy_resolver(monkeypatch)

    body = await _get(
        comp, "/api/search", source_exact=str(source), scope="project_shared", top_k=10
    )

    assert _flag_of(body, chunk.id) is False
    assert calls == []


async def test_a_later_chunk_of_the_same_file_is_false(bm25_only_components):
    comp, directory = bm25_only_components
    text = BASIC + "".join(f"\n## Part {i}\n\n" + "words " * 200 + "\n" for i in range(3))
    source, first = await _index(comp, directory, text.encode("utf-8"))
    chunks = await comp.storage.list_chunks_by_source(source)
    assert len(chunks) > 1

    body = await _get(comp, "/api/search", source_exact=str(source), top_k=20)

    flags = {r["chunk"]["id"]: r["leading_frontmatter"] for r in body["results"]}
    assert flags.pop(str(first.id)) is True
    assert flags and not any(flags.values())


async def test_an_unreadable_source_is_false_and_search_still_answers(
    bm25_only_components, monkeypatch
):
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))

    async def _boom(_storage, _path):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(sources_routes, "resolve_readable_source", _boom)

    body = await _get(comp, "/api/search", source_exact=str(source), top_k=10)

    assert _flag_of(body, chunk.id) is False


# ---------------------------------------------------------------------------
# The bulk answer, driven directly with the rows a search returned.
# ---------------------------------------------------------------------------


def _fm():
    # Imported per test, so the route tests above still run against a tree
    # without the module.
    from memtomem.web import frontmatter

    return frontmatter


def _spy_resolver(monkeypatch):
    calls: list[str] = []
    real = sources_routes.resolve_readable_source

    async def _spy(storage, path):
        calls.append(path)
        return await real(storage, path)

    monkeypatch.setattr(sources_routes, "resolve_readable_source", _spy)
    return calls


async def test_a_row_outside_the_id_boundary_is_false_and_never_read(
    bm25_only_components, monkeypatch
):
    """An out-of-project ``scope=project_shared`` hit: search may return it, its id may not."""
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    chunk.metadata = dataclasses.replace(
        chunk.metadata, scope="project_shared", project_root=directory / "other-project"
    )
    await comp.storage.upsert_chunks([chunk])
    calls = _spy_resolver(monkeypatch)

    flags = await _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None)

    assert flags == [False]
    assert calls == []


async def test_a_hold_committed_after_retrieval_is_false_and_never_read(
    bm25_only_components, monkeypatch
):
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    # Control: the retrieved row is answered while nothing holds it.
    assert await _fm().leading_frontmatter_flags(
        comp.storage, [chunk], project_context_root=None
    ) == [True]
    assert await comp.storage.hold_source(source, REDACTION_BLOCKED_HOLD)
    calls = _spy_resolver(monkeypatch)

    flags = await _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None)

    assert flags == [False]
    assert calls == []


async def test_a_row_whose_content_changed_since_retrieval_is_false(bm25_only_components):
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    retrieved = dataclasses.replace(chunk)
    chunk.content = "---\ntags: [alpha]\nowner: zqxvteam\n---\n\nRewritten."
    await comp.storage.upsert_chunks([chunk])

    flags = await _fm().leading_frontmatter_flags(
        comp.storage, [retrieved], project_context_root=None
    )

    assert flags == [False]


async def test_each_row_of_a_shared_source_is_screened_on_its_own(
    bm25_only_components, monkeypatch
):
    """A cached file read never stands in for another row's re-screen."""
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    # Same source and content, but no row by that id: the id route answers 404.
    ghost = dataclasses.replace(chunk, id=uuid4())
    calls = _spy_resolver(monkeypatch)
    screened = []
    real_screen = _fm().resolve_visible_chunk

    async def _screen(storage, chunk_id, **kw):
        screened.append(chunk_id)
        return await real_screen(storage, chunk_id, **kw)

    monkeypatch.setattr(_fm(), "resolve_visible_chunk", _screen)

    flags = await _fm().leading_frontmatter_flags(
        comp.storage, [chunk, ghost], project_context_root=None
    )

    assert flags == [True, False]
    assert screened == [chunk.id, ghost.id]
    assert calls == [str(chunk.metadata.source_file)]


async def test_a_failed_re_screen_affects_only_its_row(bm25_only_components, monkeypatch):
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    ghost = dataclasses.replace(chunk, id=uuid4())
    real_screen = _fm().resolve_visible_chunk

    async def _screen(storage, chunk_id, **kw):
        if chunk_id == ghost.id:
            raise RuntimeError("unexpected")
        return await real_screen(storage, chunk_id, **kw)

    monkeypatch.setattr(_fm(), "resolve_visible_chunk", _screen)

    flags = await _fm().leading_frontmatter_flags(
        comp.storage, [ghost, chunk], project_context_root=None
    )

    assert flags == [False, True]


async def test_probes_stop_after_the_source_limit(bm25_only_components, monkeypatch):
    comp, directory = bm25_only_components
    limit = _fm().PROBE_SOURCE_LIMIT
    assert limit == 50
    rows = []
    for i in range(limit + 5):
        _, chunk = await _index(comp, directory, BASIC.encode("utf-8"), name=f"n{i:02d}.md")
        rows.append(chunk)
    # The first candidate fails its re-screen (no row by that id): its source
    # still takes one of the slots, so the 51st source is not read.
    rows[0] = dataclasses.replace(rows[0], id=uuid4())
    calls = _spy_resolver(monkeypatch)

    flags = await _fm().leading_frontmatter_flags(comp.storage, rows, project_context_root=None)

    assert calls == [str(c.metadata.source_file) for c in rows[1:limit]]
    assert flags == [False] + [True] * (limit - 1) + [False] * 5


@pytest.mark.parametrize("change", ["later_line", "not_markdown", "redacted"])
async def test_an_ineligible_row_is_false_and_never_read(bm25_only_components, monkeypatch, change):
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    meta = chunk.metadata
    if change == "later_line":
        # Overlap can prepend the whole frontmatter to a chunk that starts later.
        chunk.metadata = dataclasses.replace(meta, start_line=5, end_line=8)
    elif change == "not_markdown":
        chunk.metadata = dataclasses.replace(meta, source_file=meta.source_file.with_suffix(".txt"))
    else:
        chunk.metadata = dataclasses.replace(meta, redaction_count=1)
    await comp.storage.upsert_chunks([chunk])
    assert chunk.content.startswith("---\n")
    calls = _spy_resolver(monkeypatch)

    flags = await _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None)

    assert flags == [False]
    assert calls == []


async def test_a_parser_error_is_false_and_search_still_answers(bm25_only_components, monkeypatch):
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))

    def _boom(_text):
        raise ValueError("unexpected")

    monkeypatch.setattr(_fm(), "leading_frontmatter", _boom)

    body = await _get(comp, "/api/search", source_exact=str(source), top_k=10)

    assert _flag_of(body, chunk.id) is False


# ---------------------------------------------------------------------------
# The file read: what reaches the path after the resolver passed it.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
async def test_a_source_replaced_by_a_named_pipe_is_false_without_waiting(
    bm25_only_components,
):
    """The resolver's checks pass a FIFO (it exists, is no symlink, has size 0)."""
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    source.unlink()
    os.mkfifo(source)
    try:
        flags = await asyncio.wait_for(
            _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None),
            timeout=10,
        )
    finally:
        # A read blocked on the pipe (the defect) is released, so the worker
        # thread does not keep the test run from exiting.
        try:
            os.close(os.open(source, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass

    assert flags == [False]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
async def test_a_named_pipe_holding_the_frontmatter_is_never_read(
    bm25_only_components, monkeypatch
):
    """Not answered from whatever a pipe delivers: only a regular file is read."""
    comp, directory = bm25_only_components
    source, chunk = await _index(comp, directory, BASIC.encode("utf-8"))
    source.unlink()
    os.mkfifo(source)
    # A reader held open keeps the written bytes queued after the writer
    # closes, so a probe that reads the pipe gets them and then EOF.
    held = os.open(source, os.O_RDONLY | os.O_NONBLOCK)
    try:
        writer = os.open(source, os.O_WRONLY | os.O_NONBLOCK)
        os.write(writer, BASIC.encode("utf-8"))
        os.close(writer)
        fifo_reads: list[int] = []
        real_read = os.read

        def _read(fd, n):
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                fifo_reads.append(fd)
            return real_read(fd, n)

        monkeypatch.setattr(os, "read", _read)
        flags = await asyncio.wait_for(
            _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None),
            timeout=10,
        )
    finally:
        os.close(held)

    assert flags == [False]
    assert fifo_reads == []


@pytest.mark.skipif(not Path("/dev/fd").is_dir(), reason="needs /dev/fd to count descriptors")
def test_a_source_replaced_by_a_directory_is_none_and_closes_its_descriptor(tmp_path):
    path = tmp_path / "note.md"
    path.mkdir()
    before = len(os.listdir("/dev/fd"))

    spans = [_fm()._read_span(path) for _ in range(20)]

    assert spans == [None] * 20
    assert len(os.listdir("/dev/fd")) == before


def test_the_read_asks_for_at_most_one_byte_past_the_limit(tmp_path, monkeypatch):
    limit = sources_routes.MAX_SOURCE_READ_BYTES
    path = tmp_path / "grown.md"
    path.write_bytes(BASIC.encode("utf-8") + b"x" * (3 * limit))
    received: list[int] = []
    real_read = os.read

    def _read(fd, n):
        part = real_read(fd, n)
        received.append(len(part))
        return part

    monkeypatch.setattr(os, "read", _read)

    assert _fm()._read_span(path) is None
    # Read through the counted call, and no further than one byte past the limit.
    assert received and sum(received) == limit + 1


@pytest.mark.parametrize("extra, expected", [(0, True), (1, False)])
def test_the_size_limit_holds_across_short_reads(tmp_path, monkeypatch, extra, expected):
    limit = sources_routes.MAX_SOURCE_READ_BYTES
    head = BASIC.encode("utf-8")
    path = tmp_path / "big.md"
    path.write_bytes(head + b"x" * (limit - len(head) + extra))
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, n: real_read(fd, min(n, 4096)))

    span = _fm()._read_span(path)

    assert (span is not None) is expected


@pytest.mark.parametrize("extra, expected", [(0, True), (1, False)])
def test_the_read_itself_enforces_the_size_limit(tmp_path, extra, expected):
    """Judged on the bytes read, not on a ``stat`` the file can outgrow."""
    limit = sources_routes.MAX_SOURCE_READ_BYTES
    head = BASIC.encode("utf-8")
    path = tmp_path / "big.md"
    path.write_bytes(head + b"x" * (limit - len(head) + extra))

    span = _fm()._read_span(path)

    assert (span is not None) is expected


async def test_the_masked_projection_gate_does_not_list_the_source(
    bm25_only_components, monkeypatch
):
    comp, directory = bm25_only_components
    _, chunk = await _index(comp, directory, BASIC.encode("utf-8"))

    async def _no_listing(*_args, **_kwargs):
        raise AssertionError("listed every chunk of the source")

    monkeypatch.setattr(comp.storage, "list_chunks_by_source", _no_listing)

    flags = await _fm().leading_frontmatter_flags(comp.storage, [chunk], project_context_root=None)

    assert flags == [True]


@pytest.mark.parametrize("count", [1, -1])
async def test_a_masked_later_chunk_makes_the_first_chunk_false(bm25_only_components, count):
    """Any masked row refuses the file, not only the row being answered.

    Any count other than 0, as the listing this replaced judged it by truthiness.
    """
    comp, directory = bm25_only_components
    text = BASIC + "".join(f"\n## Part {i}\n\n" + "words " * 200 + "\n" for i in range(3))
    source, first = await _index(comp, directory, text.encode("utf-8"))
    chunks = await comp.storage.list_chunks_by_source(source)
    later = max(chunks, key=lambda c: c.metadata.start_line)
    assert later.id != first.id
    assert not await comp.storage.source_has_redacted_chunks(source)
    later.metadata = dataclasses.replace(later.metadata, redaction_count=count)
    await comp.storage.upsert_chunks([later])
    assert await comp.storage.source_has_redacted_chunks(source)

    flags = await _fm().leading_frontmatter_flags(comp.storage, [first], project_context_root=None)

    assert flags == [False]
