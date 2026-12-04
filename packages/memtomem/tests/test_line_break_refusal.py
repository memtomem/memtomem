"""#3713: the line-break refusal names the remedy that unblocks the caller.

A source can hold a character ``str.splitlines()`` reads as a line
break and the chunker does not (U+2028, U+2029, U+0085, ``\\x0b``, ``\\x0c``,
``\\x1c``-``\\x1e``). The chunk rewriters refuse such a source (#3633, #3669).
Answering that refusal with the stale-provenance advice ("reindex the source
and retry") sends the caller into a dead end: the reindex marks every chunk of
the file read-only with no span hash, and the retry is refused again. The
refusal has its own text, which names the separators found and the step that
works: an ordinary line break where one ends a line, or the format's escape
where it is part of a value, since a literal line break inside a JSON string
(in a data file or a Markdown code block) breaks it. Then reindex and find the
entry again.

The surfaces: MCP ``mem_edit`` / ``mem_delete``, and the web ``PATCH`` /
``DELETE /api/chunks/{id}`` plus ``GET /api/chunks/{id}/source``, which the
editor opens before it patches.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.source_provenance import (
    SOURCE_READ_ONLY_DETAIL,
    STALE_SOURCE_PROVENANCE_DETAIL,
    source_span_hash,
)
from memtomem.tools import memory_mutation
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured
from memtomem.web.routes import chunks as chunk_routes

pytestmark = pytest.mark.asyncio

SURFACES = ("web", "mcp")
OPS = ("edit", "delete")

# Rows: 1 "## A", 3 "Body of A.", 5 "## B", 7 "Body of B.", 9 "## C", 11 "Body of C.".
THREE = "## A\n\nBody of A.\n\n## B\n\nBody of B.\n\n## C\n\nBody of C.\n"
NEW_BODY = "Rewritten body."


async def _index(comp, source):
    stats = await comp.index_engine.index_file(source, ingress_guarded=True)
    assert not stats.errors
    return stats


async def _write_and_index(comp, directory, text, name="a.md"):
    source = directory / name
    source.write_text(text, encoding="utf-8")
    await _index(comp, source)
    return source


async def _chunks(comp, source):
    chunks = await comp.storage.list_chunks_by_source(source)
    return sorted(chunks, key=lambda c: c.metadata.start_line)


async def _chunk(comp, source, heading):
    for chunk in await _chunks(comp, source):
        if chunk.metadata.heading_hierarchy[-1] == heading:
            return chunk
    raise AssertionError(f"no chunk under {heading!r}")


def _hand_edit(source, old: str, new: str) -> None:
    text = source.read_text(encoding="utf-8")
    assert text.count(old) == 1
    source.write_text(text.replace(old, new), encoding="utf-8")


def _web_app(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.dependency_overrides[require_configured] = lambda: None
    return app


async def _source(comp, chunk_id):
    """``(status, json)`` of the editor's ``GET /api/chunks/{id}/source``."""
    async with AsyncClient(transport=ASGITransport(app=_web_app(comp)), base_url="http://t") as c:
        resp = await c.get(f"/api/chunks/{chunk_id}/source")
    return resp.status_code, resp.json()


async def _run(comp, surface, op, chunk_id, base_hash=None):
    """``(succeeded, refusal text or None, raw)`` for one edit or delete through ``surface``."""
    if surface == "mcp":
        ctx = StubCtx(AppContext.from_components(comp))
        if op == "edit":
            raw = await memory_crud.mem_edit(str(chunk_id), NEW_BODY, ctx=ctx)
            ok = raw.startswith("Memory updated")
        else:
            raw = await memory_crud.mem_delete(chunk_id=str(chunk_id), ctx=ctx)
            ok = raw.startswith("Memory deleted")
        return ok, None if ok else raw.removeprefix("Error: "), raw
    async with AsyncClient(transport=ASGITransport(app=_web_app(comp)), base_url="http://t") as c:
        if op == "edit":
            body = {"new_content": NEW_BODY}
            if base_hash is not None:
                body["base_hash"] = base_hash
            raw = await c.patch(f"/api/chunks/{chunk_id}", json=body)
        else:
            raw = await c.delete(f"/api/chunks/{chunk_id}")
    if raw.status_code == 200:
        return True, None, raw
    detail = raw.json().get("detail") if raw.status_code == 409 else None
    return False, detail if isinstance(detail, str) else None, raw


def _assert_names_the_remedy(refusal, separators: list[str], line: int) -> None:
    """The caller-facing text, pinned apart from the formatter that builds it.

    One text for every file: whether a character is prose or part of a value
    (a JSON string, in a data file or in a Markdown code block) is not something
    the refusal can know, so it names both repairs and leaves the choice to the
    caller. A bare "replace with a line break" breaks a JSON string (#3786 review).
    """
    assert isinstance(refusal, str), refusal
    for separator in separators:
        assert separator in refusal, refusal
    assert f"line {line}" in refusal, refusal
    assert "ordinary line break where it ends a line" in refusal, refusal
    assert "escape where it is part of a value" in refusal, refusal
    escape = chr(92) + "u" + separators[0].removeprefix("U+").lower()
    assert escape in refusal, refusal
    assert "reindex" in refusal, refusal
    assert "find the entry again" in refusal, refusal
    assert "Nothing was written" in refusal, refusal
    assert refusal != STALE_SOURCE_PROVENANCE_DETAIL
    from memtomem.tools.memory_writer import non_lf_line_break_refusal

    assert refusal == non_lf_line_break_refusal(separators, line)


@pytest.fixture
def spies(bm25_only_components, monkeypatch):
    """Witnesses that a refusal restored, re-indexed and invalidated nothing."""
    comp, _ = bm25_only_components
    index = AsyncMock(wraps=comp.index_engine.index_file)
    monkeypatch.setattr(comp.index_engine, "index_file", index)
    restores = []
    for module in (memory_crud, memory_mutation, chunk_routes):
        restore = Mock(wraps=module.restore_pre_image_quietly)
        monkeypatch.setattr(module, "restore_pre_image_quietly", restore)
        restores.append(restore)
    invalidate = Mock(wraps=comp.search_pipeline.invalidate_cache)
    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate)
    return index, restores, invalidate


def _assert_untouched(spies) -> None:
    index, restores, invalidate = spies
    index.assert_not_awaited()
    for restore in restores:
        restore.assert_not_called()
    invalidate.assert_not_called()


def _landed(source, op) -> bool:
    text = source.read_text(encoding="utf-8")
    if op == "edit":
        return NEW_BODY in text
    return "## A" not in text


# ── refused, with the remedy named ───────────────────────────────────────


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_separator_after_the_span_is_refused_with_the_remedy(
    bm25_only_components, spies, surface, op
):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    a = await _chunk(comp, source, "## A")
    # Outside A's span, so its hash still holds and the rewrite reaches the check.
    _hand_edit(source, "Body of C.", "Body\u2028of C.")
    lines = source.read_text(encoding="utf-8").splitlines()
    assert (
        source_span_hash(lines, a.metadata.start_line, a.metadata.end_line)
        == a.metadata.source_span_hash
    )
    before = source.read_bytes()
    spies[0].reset_mock()

    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 11)
    assert source.read_bytes() == before
    _assert_untouched(spies)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_separator_before_the_span_is_refused_with_the_remedy(
    bm25_only_components, spies, surface, op
):
    """A separator ahead of the span shifts the ``splitlines()`` rows, so the
    span check alone would fail first and answer the stale advice."""
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    b = await _chunk(comp, source, "## B")
    _hand_edit(source, "Body of A.", "Body\u2028of A.")
    before = source.read_bytes()
    spies[0].reset_mock()

    ok, refusal, raw = await _run(comp, surface, op, b.id)

    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 3)
    assert source.read_bytes() == before
    _assert_untouched(spies)


@pytest.mark.parametrize("where", ["before", "after"])
async def test_the_editor_source_route_answers_the_remedy(bm25_only_components, where):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    b = await _chunk(comp, source, "## B")
    if where == "before":
        _hand_edit(source, "Body of A.", "Body\u2028of A.")
        line = 3
    else:
        _hand_edit(source, "Body of C.", "Body\u2028of C.")
        line = 11

    status, body = await _source(comp, b.id)

    assert status == 409, body
    _assert_names_the_remedy(body.get("detail"), ["U+2028"], line)


async def test_every_separator_kind_in_the_file_is_named(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    a = await _chunk(comp, source, "## A")
    _hand_edit(source, "Body of B.", "Body\u2029of B.")
    _hand_edit(source, "Body of C.", "Body\u2028of C.\u2029")

    ok, refusal, raw = await _run(comp, "mcp", "edit", a.id)

    assert not ok, raw
    # In order of first appearance, each kind once; the line is the first one's.
    _assert_names_the_remedy(refusal, ["U+2029", "U+2028"], 7)
    assert refusal.index("U+2029") < refusal.index("U+2028")
    assert refusal.count("U+2029") == 1


# ── unchanged: a genuinely stale span ────────────────────────────────────


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_an_lf_only_stale_span_keeps_the_stale_advice(bm25_only_components, surface, op):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    a = await _chunk(comp, source, "## A")
    _hand_edit(source, "Body of A.", "Body of A, changed.")

    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert not ok, raw
    assert refusal == STALE_SOURCE_PROVENANCE_DETAIL


# ── following the remedy works ───────────────────────────────────────────


async def _assert_read_only_after_reindex(comp, source):
    await _index(comp, source)
    chunks = await _chunks(comp, source)
    assert chunks
    assert all(c.metadata.source_read_only for c in chunks)
    assert all(c.metadata.source_span_hash is None for c in chunks)


async def _retry_after_reindex(comp, surface, op, source, heading):
    """Find the entry again, as the refusal says, and retry the way each surface does."""
    chunk = await _chunk(comp, source, heading)
    base_hash = None
    if surface == "web" and op == "edit":
        status, body = await _source(comp, chunk.id)
        if status != 200:
            return False, body.get("detail"), body
        base_hash = body["base_hash"]
    return await _run(comp, surface, op, chunk.id, base_hash=base_hash)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_following_the_remedy_unblocks_the_retry(bm25_only_components, surface, op):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    a = await _chunk(comp, source, "## A")
    _hand_edit(source, "Body of C.", "Body\u2028of C.")
    ok, refusal, raw = await _run(comp, surface, op, a.id)
    assert not ok, raw
    # The response that directs the recovery below.
    _assert_names_the_remedy(refusal, ["U+2028"], 11)

    # A reindex alone does not clear it: every chunk is now read-only, and the
    # retry is refused with the same remedy rather than the bare read-only text (#3793).
    # Straight at the row: the editor's ``GET /source`` names it only as a condition.
    await _assert_read_only_after_reindex(comp, source)
    a = await _chunk(comp, source, "## A")
    ok, refusal, raw = await _run(comp, surface, op, a.id)
    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 11)

    # The new advice: ordinary line breaks, reindex, find the entry again.
    _hand_edit(source, "Body\u2028of C.", "Body\nof C.")
    await _index(comp, source)
    a = await _chunk(comp, source, "## A")
    assert not a.metadata.source_read_only
    assert a.metadata.source_span_hash is not None

    ok, refusal, raw = await _retry_after_reindex(comp, surface, op, source, "## A")

    assert (ok, refusal) == (True, None), raw
    assert _landed(source, op)


async def test_fixing_only_one_kind_of_several_stays_read_only(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, THREE)
    _hand_edit(source, "Body of B.", "Body\u2029of B.")
    _hand_edit(source, "Body of C.", "Body\u2028of C.")

    _hand_edit(source, "Body\u2028of C.", "Body\nof C.")
    await _assert_read_only_after_reindex(comp, source)
    # The refusal names what is left, and where (#3793).
    ok, refusal, raw = await _retry_after_reindex(comp, "mcp", "edit", source, "## A")
    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2029"], 7)

    _hand_edit(source, "Body\u2029of B.", "Body\nof B.")
    await _index(comp, source)
    ok, refusal, raw = await _retry_after_reindex(comp, "mcp", "edit", source, "## A")

    assert (ok, refusal) == (True, None), raw
    assert _landed(source, "edit")


# ── writer level: every separator kind ───────────────────────────────────

SEPARATORS = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


async def test_the_separator_set_is_what_splitlines_splits_on():
    from memtomem.tools.memory_writer import _NON_LF_LINE_BREAKS

    splits = {
        chr(cp)
        for cp in range(0x110000)
        if cp != 0x0A and not 0xD800 <= cp <= 0xDFFF and len(f"a{chr(cp)}b".splitlines()) > 1
    }

    assert set(_NON_LF_LINE_BREAKS) == splits
    assert len(_NON_LF_LINE_BREAKS) == len(splits)
    # The rewrite reads with universal newlines, so of these only CR never reaches it.
    assert splits == set(SEPARATORS) | {"\r"}


@pytest.mark.parametrize("separator", SEPARATORS, ids=lambda s: f"U+{ord(s):04X}")
async def test_remove_lines_names_each_separator_kind(tmp_path, separator):
    from memtomem.tools.memory_writer import NonLfLineBreakError, remove_lines

    source = tmp_path / "a.md"
    text = THREE.replace("Body of C.", f"Body{separator}of C.")
    source.write_text(text, encoding="utf-8", newline="")
    lines = THREE.splitlines()
    before = source.read_bytes()

    with pytest.raises(NonLfLineBreakError) as caught:
        remove_lines(source, 1, 4, expected_source_span_hash=source_span_hash(lines, 1, 4))

    assert (caught.value.separators, caught.value.line) == ([f"U+{ord(separator):04X}"], 11)
    assert source.read_bytes() == before


async def test_remove_lines_does_not_refuse_crlf(tmp_path):
    from memtomem.tools.memory_writer import remove_lines

    source = tmp_path / "a.md"
    source.write_bytes(THREE.replace("\n", "\r\n").encode("utf-8"))
    lines = THREE.splitlines()

    remove_lines(source, 1, 4, expected_source_span_hash=source_span_hash(lines, 1, 4))

    assert b"## A" not in source.read_bytes()


def _rewrite(name):
    from memtomem.tools import memory_writer

    def call(source, start, end, span_hash):
        if name == "remove_lines":
            return memory_writer.remove_lines(
                source, start, end, expected_source_span_hash=span_hash
            )
        if name == "replace_lines":
            return memory_writer.replace_lines(
                source, start, end, NEW_BODY, expected_source_span_hash=span_hash
            )
        return memory_writer.replace_chunk_body(
            source,
            start,
            end,
            NEW_BODY,
            base=memory_writer.IndexedBase(content="## B\n\nBody of B."),
            expected_source_span_hash=span_hash,
        )

    return call


@pytest.mark.parametrize("name", ["remove_lines", "replace_lines", "replace_chunk_body"])
async def test_each_rewriter_asks_ahead_of_the_span_check(tmp_path, name):
    """A separator before the span shifts the rows, so the span check would fail first."""
    from memtomem.tools.memory_writer import NonLfLineBreakError

    source = tmp_path / "a.md"
    source.write_text(THREE.replace("Body of A.", f"Body{chr(0x2028)}of A."), encoding="utf-8")
    lines = THREE.splitlines()
    before = source.read_bytes()

    with pytest.raises(NonLfLineBreakError) as caught:
        _rewrite(name)(source, 5, 8, source_span_hash(lines, 5, 8))

    assert (caught.value.separators, caught.value.line) == (["U+2028"], 3)
    assert source.read_bytes() == before


# ── inside a value: the format's escape is the repair ────────────────────

# Rows: 1 "{", 2 "first", 3 "second", 4 "third", 5 "}"; one chunk, rows 2-5.
JSON_SOURCE = '{\n  "first": "one",\n  "second": "two",\n  "third": "three"\n}\n'
JSON_SEPARATOR = chr(0x2028)
# The JSON escape for that separator: six ASCII characters, the same value.
JSON_ESCAPE = chr(92) + "u2028"


async def _json_chunk(comp, source):
    chunks = await _chunks(comp, source)
    assert len(chunks) == 1, [c.metadata.start_line for c in chunks]
    return chunks[0]


async def _json_source_with_separator(comp, mem_dir):
    source = await _write_and_index(comp, mem_dir, JSON_SOURCE, name="notes.json")
    chunk = await _json_chunk(comp, source)
    assert not chunk.metadata.source_read_only
    # Valid JSON: a raw U+2028 is allowed inside a string.
    _hand_edit(source, '"three"', f'"thr{JSON_SEPARATOR}ee"')
    import json

    assert json.loads(source.read_text(encoding="utf-8"))["third"] == f"thr{JSON_SEPARATOR}ee"
    return source, chunk


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_json_source_is_offered_the_escape(bm25_only_components, spies, surface, op):
    comp, mem_dir = bm25_only_components
    source, chunk = await _json_source_with_separator(comp, mem_dir)
    before = source.read_bytes()
    spies[0].reset_mock()

    ok, refusal, raw = await _run(comp, surface, op, chunk.id)

    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 4)
    assert source.read_bytes() == before
    _assert_untouched(spies)


async def test_the_editor_source_route_offers_a_json_source_the_escape(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source, chunk = await _json_source_with_separator(comp, mem_dir)

    status, body = await _source(comp, chunk.id)

    assert status == 409, body
    _assert_names_the_remedy(body.get("detail"), ["U+2028"], 4)


@pytest.mark.parametrize("surface", SURFACES)
async def test_following_the_json_remedy_keeps_the_file_valid(bm25_only_components, surface):
    import json

    comp, mem_dir = bm25_only_components
    source, chunk = await _json_source_with_separator(comp, mem_dir)
    ok, refusal, raw = await _run(comp, surface, "delete", chunk.id)
    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 4)

    # The remedy the refusal names: the escape, which keeps the file valid JSON
    # and its value unchanged. (A literal line break there would not parse.)
    _hand_edit(source, JSON_SEPARATOR, JSON_ESCAPE)
    assert json.loads(source.read_text(encoding="utf-8"))["third"] == f"thr{JSON_SEPARATOR}ee"
    await _index(comp, source)
    chunk = await _json_chunk(comp, source)
    assert not chunk.metadata.source_read_only
    assert chunk.metadata.source_span_hash is not None

    ok, refusal, raw = await _run(comp, surface, "delete", chunk.id)

    assert (ok, refusal) == (True, None), raw
    assert '"third"' not in source.read_text(encoding="utf-8")


# Rows: 1 "## A", 3 "Body of A.", 5 "## C", 7 "```json", 8 the JSON value, 9 "```".
FENCED_JSON = '## A\n\nBody of A.\n\n## C\n\n```json\n{"k": "v"}\n```\n'


@pytest.mark.parametrize("surface", SURFACES)
async def test_json_in_a_markdown_code_block_is_offered_the_escape(bm25_only_components, surface):
    """Markdown is no promise of prose: a value in a code block needs the escape too."""
    import json

    comp, mem_dir = bm25_only_components
    source = await _write_and_index(comp, mem_dir, FENCED_JSON)
    a = await _chunk(comp, source, "## A")
    _hand_edit(source, '"v"', f'"v{JSON_SEPARATOR}w"')
    ok, refusal, raw = await _run(comp, surface, "delete", a.id)
    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 8)

    # The escape keeps the example valid JSON with the same value.
    _hand_edit(source, JSON_SEPARATOR, JSON_ESCAPE)
    block = source.read_text(encoding="utf-8").split("\n")[7]
    assert json.loads(block) == {"k": f"v{JSON_SEPARATOR}w"}
    await _index(comp, source)
    ok, refusal, raw = await _retry_after_reindex(comp, surface, "delete", source, "## A")

    assert (ok, refusal) == (True, None), raw
    assert "## A" not in source.read_text(encoding="utf-8")


# ── #3793: a file indexed while it already held a separator ──────────────
#
# Every chunk of such a file is stored read-only with no span hash, so the
# surfaces stop at the stored-flag gate before any rewriter runs. That gate now
# sends the chunk down the same path a write takes (the same locks, relink and
# privacy gates, the same pre-image read), and the rewrite is replaced by
# ``explain_read_only_span``, which writes nothing: it names the line-break
# repair when the file holds such a break, and keeps the read-only text otherwise.

THREE_WITH_SEPARATOR = THREE.replace("Body of C.", "Body\u2028of C.")


async def _indexed_with_separator(comp, mem_dir, text=THREE_WITH_SEPARATOR):
    source = await _write_and_index(comp, mem_dir, text)
    chunks = await _chunks(comp, source)
    assert chunks
    assert all(c.metadata.source_read_only for c in chunks)
    assert all(c.metadata.source_span_hash is None for c in chunks)
    return source


@pytest.fixture
def explain_spies(monkeypatch):
    """Witnesses that the stand-in for the rewrite ran, on whichever surface."""
    found = []
    for module in (memory_crud, memory_mutation, chunk_routes):
        original = getattr(module, "explain_read_only_span", None)
        if original is None:
            continue
        spy = Mock(wraps=original)
        monkeypatch.setattr(module, "explain_read_only_span", spy)
        found.append(spy)
    return found


def _explained(explain_spies) -> int:
    return sum(spy.call_count for spy in explain_spies)


async def _row_state(comp, source):
    return [
        (c.id, c.metadata.source_read_only, c.metadata.source_span_hash)
        for c in await _chunks(comp, source)
    ]


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_file_indexed_with_a_separator_names_the_remedy(
    bm25_only_components, spies, surface, op
):
    """The issue's order: the reindex (or the watcher) came before the first edit."""
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    before = source.read_bytes()
    rows = await _row_state(comp, source)
    spies[0].reset_mock()

    # Straight at the row, without the editor's ``GET /source`` first.
    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 11)
    assert source.read_bytes() == before
    _assert_untouched(spies)
    assert await _row_state(comp, source) == rows
    assert not await comp.storage.is_source_held(source)

    # The remedy it names: a line break, reindex, find the entry again.
    _hand_edit(source, "Body\u2028of C.", "Body\nof C.")
    await _index(comp, source)
    ok, refusal, raw = await _retry_after_reindex(comp, surface, op, source, "## A")

    assert (ok, refusal) == (True, None), raw
    assert _landed(source, op)


def _forbid_reading_the_file(monkeypatch):
    from memtomem.web.routes import sources as sources_routes

    def _must_not_run(*_a, **_k):
        raise AssertionError("the file was consulted")

    async def _must_not_run_async(*_a, **_k):
        raise AssertionError("the file was consulted")

    monkeypatch.setattr(sources_routes, "resolve_readable_source", _must_not_run_async)
    monkeypatch.setattr(sources_routes, "read_resolved_source", _must_not_run)


async def test_the_editor_source_route_names_the_repair_as_a_condition(
    bm25_only_components, explain_spies, monkeypatch
):
    """#3807: the editor opens ``GET /source`` first, and is told the repair there.

    As a condition, from nothing read: a diagnosis there needs a read bound to
    the stored key with no side effects, which the write path's pre-image read
    is not. The ``PATCH`` and ``DELETE`` it fronts name the separator found.
    """
    _forbid_reading_the_file(monkeypatch)
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    before = source.read_bytes()

    status, body = await _source(comp, a.id)

    assert status == 409, body
    detail = body.get("detail")
    assert isinstance(detail, str), body
    # The generic text, then the repair; a client matching the prefix still matches.
    assert detail.startswith(SOURCE_READ_ONLY_DETAIL), detail
    # A condition, not a finding: nothing was read, so nothing is claimed found.
    assert " If the file holds any of " in detail, detail
    assert "first on line" not in detail, detail
    assert "U+2028" in detail, detail
    assert "ordinary line break where it ends a line" in detail, detail
    # The escape is the character's own; one example alone was misread as the
    # escape for every separator listed.
    assert "escape for that same character" in detail, detail
    assert "U+2028 becomes \\u2028" in detail, detail
    assert "U+0085 becomes \\u0085" in detail, detail
    assert "reindex the file, find the entry again" in detail, detail
    assert _explained(explain_spies) == 0
    assert source.read_bytes() == before
    assert not await comp.storage.is_source_held(source)


async def test_the_condition_names_what_the_indexer_counts_and_no_more():
    """Every separator that makes a file read-only is named, and CR is not.

    The indexer reads with universal newlines, so a CR never reaches the check:
    naming it would send a CRLF file's owner to repair nothing.
    """
    from memtomem.indexing.redaction_exemption import indexer_text
    from memtomem.tools.memory_writer import (
        require_lf_line_breaks,
        stored_read_only_source_refusal,
    )

    import re

    detail = stored_read_only_source_refusal()
    listed = detail.split(" If the file holds any of ", 1)[1].split(", characters", 1)[0]

    assert set(re.findall(r"U\+[0-9A-F]{4}", listed)) == {
        f"U+{ord(separator):04X}" for separator in SEPARATORS
    }, listed
    assert "U+000D" not in detail, detail
    require_lf_line_breaks(indexer_text(b"one\r\ntwo\rthree\n"))


async def test_following_the_condition_opens_the_editor(bm25_only_components):
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    status, _body = await _source(comp, a.id)
    assert status == 409

    _hand_edit(source, "Body of C.", "Body\nof C.")
    await _index(comp, source)
    a = await _chunk(comp, source, "## A")
    status, body = await _source(comp, a.id)

    assert status == 200, body
    assert "Body of A." in body["text"], body


async def test_the_editor_source_route_keeps_a_read_only_root_generic(
    bm25_only_components, tmp_path, monkeypatch
):
    """A root declared read-only is why such a chunk is refused: no line-break condition."""
    _forbid_reading_the_file(monkeypatch)
    comp, _mem_dir = bm25_only_components
    indexing = comp.config.indexing
    vault = tmp_path / "vault"
    vault.mkdir()
    indexing.memory_dirs = [*indexing.memory_dirs, vault]
    source = await _indexed_with_separator(comp, vault)
    indexing.memory_dirs = [d for d in indexing.memory_dirs if d != vault]
    indexing.read_only_memory_dirs = [vault]
    a = await _chunk(comp, source, "## A")

    status, body = await _source(comp, a.id)

    assert (status, body.get("detail")) == (409, SOURCE_READ_ONLY_DETAIL), body


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_read_only_row_of_an_lf_only_file_keeps_the_read_only_text(
    bm25_only_components, spies, explain_spies, surface, op
):
    """The stand-in ran, found nothing, and answered the read-only text.

    The flag is still set (the file was repaired but not reindexed), so the
    surface reaches the stand-in; a source with no separator is read-only for
    another reason the store does not record, and keeps the generic answer.
    """
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    _hand_edit(source, "Body\u2028of C.", "Body\nof C.")
    before = source.read_bytes()
    rows = await _row_state(comp, source)
    spies[0].reset_mock()

    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert (ok, refusal) == (False, SOURCE_READ_ONLY_DETAIL), raw
    assert _explained(explain_spies) == 1
    assert source.read_bytes() == before
    _assert_untouched(spies)
    assert await _row_state(comp, source) == rows


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_failing_diagnosis_restores_and_reindexes_nothing(
    bm25_only_components, spies, monkeypatch, surface, op
):
    """The stand-in runs outside the rewrite's rollback region: it wrote nothing."""
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    before = source.read_bytes()

    calls = []

    def _boom(data):
        calls.append(data)
        raise RuntimeError("diagnosis failed")

    for module in (memory_crud, memory_mutation, chunk_routes):
        monkeypatch.setattr(module, "explain_read_only_span", _boom)
    spies[0].reset_mock()

    if (surface, op) == ("web", "delete"):
        # The route has no catch-all of its own; the error reaches the server.
        with pytest.raises(RuntimeError, match="diagnosis failed"):
            await _run(comp, surface, op, a.id)
    else:
        ok, _refusal, raw = await _run(comp, surface, op, a.id)
        assert not ok, raw
        if surface == "web":
            assert raw.status_code == 500, raw.text
        else:
            # ``error_handler`` words the failure; it is not a refusal text.
            assert "diagnosis failed" in raw, raw

    # It ran once, on the pre-image, and nothing was restored or re-indexed.
    assert calls == [before]
    assert source.read_bytes() == before
    index, restores, _invalidate = spies
    index.assert_not_awaited()
    for restore in restores:
        restore.assert_not_called()


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_an_unreadable_source_keeps_the_read_only_text(
    bm25_only_components, spies, explain_spies, monkeypatch, surface, op
):
    """A read that fails is answered as the flag was before it was diagnosed.

    Not a 500 on the web and not the server's error wording on MCP: the chunk
    was refused at its stored flag before #3793, with nothing read.
    """
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    before = source.read_bytes()

    def _denied(_path):
        raise PermissionError(13, "Permission denied")

    for module in (memory_crud, memory_mutation, chunk_routes):
        monkeypatch.setattr(module, "read_bound_pre_image", _denied)
    spies[0].reset_mock()

    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert (ok, refusal) == (False, SOURCE_READ_ONLY_DETAIL), raw
    assert _explained(explain_spies) == 0
    assert source.read_bytes() == before
    _assert_untouched(spies)


@pytest.mark.parametrize("surface", SURFACES)
async def test_invalid_utf8_beside_the_separator_still_names_it(bm25_only_components, surface):
    """The indexer read the file with replacement decoding when it set the flag."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "a.md"
    source.write_bytes(
        THREE_WITH_SEPARATOR.encode("utf-8").replace(b"Body of B.", b"Body of \xffB.")
    )
    await _index(comp, source)
    a = await _chunk(comp, source, "## A")
    assert a.metadata.source_read_only

    ok, refusal, raw = await _run(comp, surface, "edit", a.id)

    assert not ok, raw
    _assert_names_the_remedy(refusal, ["U+2028"], 11)


# ── the read stays behind the gates a write meets ────────────────────────


@pytest.mark.parametrize("surface", SURFACES)
async def test_a_masked_row_is_not_diagnosed(bm25_only_components, explain_spies, surface):
    import dataclasses

    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    a.metadata = dataclasses.replace(a.metadata, redaction_count=1)
    await comp.storage.upsert_chunks([a])

    ok, refusal, raw = await _run(comp, surface, "delete", a.id)

    assert (ok, refusal) == (False, SOURCE_READ_ONLY_DETAIL), raw
    assert _explained(explain_spies) == 0


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_read_only_root_is_not_diagnosed(
    bm25_only_components, explain_spies, tmp_path, surface, op
):
    comp, _mem_dir = bm25_only_components
    indexing = comp.config.indexing
    vault = tmp_path / "vault"
    vault.mkdir()
    indexing.memory_dirs = [*indexing.memory_dirs, vault]
    source = await _indexed_with_separator(comp, vault)
    indexing.memory_dirs = [d for d in indexing.memory_dirs if d != vault]
    indexing.read_only_memory_dirs = [vault]
    assert comp.index_engine.is_read_only_source(source)
    a = await _chunk(comp, source, "## A")

    ok, refusal, raw = await _run(comp, surface, op, a.id)

    assert (ok, refusal) == (False, SOURCE_READ_ONLY_DETAIL), raw
    assert _explained(explain_spies) == 0


async def test_mem_dedup_remove_keeps_its_early_refusal(
    bm25_only_components, explain_spies, monkeypatch
):
    """Only ``mem_delete`` diagnoses: the dedup removal shares the delete core,
    and refuses at the flag before its pair check reads either member's file."""
    from memtomem.server.tools import dedup_decay
    from memtomem.server.tools.dedup_decay import mem_dedup_remove

    async def _must_not_run(*_a, **_k):
        raise AssertionError("the pair check ran")

    monkeypatch.setattr(dedup_decay, "_check_pair", _must_not_run)
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    other = await _write_and_index(comp, mem_dir, "## A\n\nBody of A.\n", name="b.md")
    keep = (await _chunks(comp, other))[0]
    before = source.read_bytes()

    raw = await mem_dedup_remove(
        remove_id=str(a.id), keep_id=str(keep.id), ctx=StubCtx(AppContext.from_components(comp))
    )

    assert raw == f"Error: {SOURCE_READ_ONLY_DETAIL}", raw
    assert _explained(explain_spies) == 0
    assert source.read_bytes() == before


async def test_a_row_masked_under_the_lock_is_refused_before_any_read(
    bm25_only_components, explain_spies, monkeypatch
):
    """``PATCH`` judges the mask on the chunk it re-fetched under the lock too.

    The stored read-only flag used to refuse such a chunk there; it no longer
    does, so the fresh row's own mask check is what stops it.
    """
    import dataclasses

    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    unmasked = dataclasses.replace(a, metadata=dataclasses.replace(a.metadata))
    a.metadata = dataclasses.replace(a.metadata, redaction_count=1)
    await comp.storage.upsert_chunks([a])

    async def _preflight(*_a, **_k):
        return unmasked

    def _must_not_read(*_a, **_k):
        raise AssertionError("the source was read")

    monkeypatch.setattr(chunk_routes, "_screened_chunk", _preflight)
    monkeypatch.setattr(memory_mutation, "read_bound_pre_image", _must_not_read)

    ok, refusal, raw = await _run(comp, "web", "edit", a.id)

    assert (ok, refusal) == (False, "masked_projection_read_only"), raw
    assert _explained(explain_spies) == 0


async def test_a_read_only_row_meets_the_privacy_preflight(bm25_only_components, explain_spies):
    """A stated change: the row now goes through the write path's preflight.

    A file that gained content which may not be indexed is refused and held, as
    a writable row's edit is, before anything about its line breaks is said.
    """
    comp, mem_dir = bm25_only_components
    source = await _indexed_with_separator(comp, mem_dir)
    a = await _chunk(comp, source, "## A")
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    with source.open("a", encoding="utf-8") as fh:
        fh.write(f"\n## D\n\naws key {key}\n")
    before = source.read_bytes()

    ok, refusal, raw = await _run(comp, "mcp", "edit", a.id)

    assert not ok, raw
    assert "refused" in raw
    assert "U+2028" not in raw
    assert source.read_bytes() == before
    assert await comp.storage.is_source_held(source)
    assert _explained(explain_spies) == 0
