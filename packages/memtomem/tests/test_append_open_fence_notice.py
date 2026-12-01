"""An append to a file that already ends inside an open code fence says so (#3632).

#3618 refuses an entry that would leave a fence open, but a file can already end
inside one (an entry written before that fix, a truncated record, a hand edit).
The Markdown chunker reads an unclosed fence as running to the end of the file,
so an entry appended after it is read as code. The append still succeeds, as it
must not make the file unwritable; the write result now names the fence.
"""

from __future__ import annotations

import re

import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext

NOTE = re.compile(r"code fence opened at line (\d+)")


@pytest.fixture
def store(bm25_only_components):
    comp, mem_dir = bm25_only_components
    app = AppContext.from_components(comp)
    return app, StubCtx(app), mem_dir


async def _seed(app, path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    await app.index_engine.index_file(path, ingress_guarded=True)


async def _add(ctx, **kwargs) -> str:
    from memtomem.server.tools.memory_crud import mem_add

    result = await mem_add(ctx=ctx, **kwargs)  # type: ignore[arg-type]
    assert result.startswith("Memory added to "), result
    return result


async def _chunks(app, path) -> list:
    return list(await app.storage.list_chunks_by_source(path))


async def _found(ctx, token: str, tag: str | None = None) -> bool:
    """Whether ``mem_search`` (BM25 here) returns a result holding ``token``."""
    from memtomem.server.tools.search import mem_search

    out = await mem_search(query=token, tag_filter=tag, record=False, ctx=ctx)  # type: ignore[arg-type]
    # An error reply or an unavailable search leg holds no token either.
    assert out.startswith(("Found ", "No results found")), out
    assert "unavailable" not in out, out
    return token in out


OPEN = "## Earlier\n\nSome prose.\n\n```\nprint('left open')\n"
BALANCED = "## Earlier\n\nSome prose.\n\n```\nprint('closed')\n```\n"


class TestMemAdd:
    @pytest.mark.asyncio
    async def test_an_append_after_an_open_fence_names_the_fence(self, store):
        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, OPEN)

        result = await _add(
            ctx, content="zqswallowed body", title="New", tags=["zqtag"], file="day.md"
        )

        # The entry is on disk and its body is stored, but inside the earlier
        # section's chunk: no chunk carries its tag.
        assert "zqswallowed body" in path.read_text(encoding="utf-8")
        chunks = await _chunks(app, path)
        assert any("zqswallowed body" in c.content for c in chunks)
        assert not any("zqtag" in c.metadata.tags for c in chunks)
        assert await _found(ctx, "zqswallowed")
        assert not await _found(ctx, "zqswallowed", tag="zqtag")
        # Line 5 is the bare opener of the seeded text.
        assert NOTE.findall(result) == ["5"], result

    @pytest.mark.asyncio
    async def test_a_balanced_file_gets_no_note(self, store):
        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, BALANCED)

        result = await _add(ctx, content="zqfree body", title="New", tags=["zqtag"], file="day.md")

        assert NOTE.findall(result) == [], result
        tagged = [c for c in await _chunks(app, path) if "zqtag" in c.metadata.tags]
        assert len(tagged) == 1 and "zqfree body" in tagged[0].content
        assert await _found(ctx, "zqfree")
        assert await _found(ctx, "zqfree", tag="zqtag")

    @pytest.mark.asyncio
    async def test_an_entry_that_re_pairs_the_fence_is_still_noted(self, store):
        """The note judges the file as it was, not how the entry pairs with it.

        The title's ``~~~`` closes the old fence, so ``## Kept`` and the entry's
        tags are indexed; the note is still given, since the file ended inside
        a fence when the write was judged ("may be read as code").
        """
        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, "## Earlier\n\n~~~\nleft open\n")

        result = await _add(
            ctx,
            content="zqfindable body\n~~~",
            title="Before\n~~~\n## Kept",
            tags=["zqkept"],
            file="day.md",
        )

        assert NOTE.findall(result) == ["3"], result
        tagged = [c for c in await _chunks(app, path) if "zqkept" in c.metadata.tags]
        assert tagged and any("zqfindable body" in c.content for c in tagged), tagged
        assert any("Kept" in c.metadata.heading_hierarchy[-1] for c in tagged), tagged
        assert await _found(ctx, "zqfindable", tag="zqkept")

    @pytest.mark.asyncio
    async def test_a_replay_returns_the_original_note(self, store):
        from memtomem.server.tools.memory_crud import _REPLAY_MARKER, mem_add

        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, OPEN)
        first = await mem_add(  # type: ignore[arg-type]
            content="zqonce", title="New", file="day.md", idempotency_key="k1", ctx=ctx
        )
        # Closed by hand after the write: the replay reports the write it replays.
        path.write_text(path.read_text(encoding="utf-8") + "```\n", encoding="utf-8")
        before = path.read_bytes()

        second = await mem_add(  # type: ignore[arg-type]
            content="zqonce", title="New", file="day.md", idempotency_key="k1", ctx=ctx
        )

        assert NOTE.findall(first) == ["5"], first
        assert _REPLAY_MARKER in second and second.startswith(first), second
        assert path.read_bytes() == before


class TestMemBatchAdd:
    @pytest.mark.asyncio
    async def test_a_batch_after_an_open_fence_names_it_and_replays_it(self, store):
        from memtomem.server.tools.memory_crud import _REPLAY_MARKER, mem_batch_add

        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, OPEN)
        entries = [{"key": "One", "value": "zqone"}, {"key": "Two", "value": "zqtwo"}]

        first = await mem_batch_add(  # type: ignore[arg-type]
            entries=entries, file=str(path), idempotency_key="kb", ctx=ctx
        )
        path.write_text(path.read_text(encoding="utf-8") + "```\n", encoding="utf-8")
        before = path.read_bytes()
        second = await mem_batch_add(  # type: ignore[arg-type]
            entries=entries, file=str(path), idempotency_key="kb", ctx=ctx
        )

        assert first.startswith("Batch add complete"), first
        assert NOTE.findall(first) == ["5"], first
        assert _REPLAY_MARKER in second and second.startswith(first), second
        assert path.read_bytes() == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("entries", [[], [{"content": ""}]], ids=["empty", "all_blank"])
    async def test_a_batch_that_appends_nothing_gives_no_note(self, store, entries):
        from memtomem.server.tools.memory_crud import mem_batch_add

        app, ctx, mem_dir = store
        path = mem_dir / "day.md"
        await _seed(app, path, OPEN)
        before = path.read_bytes()

        result = await mem_batch_add(entries, file=str(path), ctx=ctx)  # type: ignore[arg-type]

        assert result.startswith("Batch add complete"), result
        assert path.read_bytes() == before
        assert NOTE.findall(result) == [], result


# ── the reading and the note ─────────────────────────────────────────────


class TestUnclosedFenceOpener:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("## A\n\n```py\ncode\n", ("```", 3)),
            ("## A\n\n```\ncode\n```\n", None),
            ("~~~~\ncode\n~~~\n", ("~~~~", 1)),
            ("## A\n\ntext\n```", ("```", 4)),
            ("", None),
        ],
        ids=["open", "closed", "tilde_closer_too_short", "opener_last_no_newline", "empty"],
    )
    def test_reading(self, text, expected):
        from memtomem.chunking.markdown import unclosed_fence, unclosed_fence_opener

        assert unclosed_fence_opener(text) == expected
        assert unclosed_fence(text) == (None if expected is None else expected[0])


def _judged(data: bytes, name: str = "day.md"):
    from pathlib import Path

    from memtomem.tools.memory_writer import JudgedSource

    return JudgedSource(data=data, identity=None, existed=True, source_path=Path("/m") / name)


def _appended(judged, text: str = "\n## Entry\n\nbody\n"):
    from memtomem.tools.memory_writer import Appended, WrittenSource

    return Appended(text, WrittenSource(judged.source_path, None))


def _note(data: bytes, name: str = "day.md", text: str = "\n## Entry\n\nbody\n"):
    from memtomem.tools.memory_mutation import preexisting_open_fence_notice

    judged = _judged(data, name)
    return preexisting_open_fence_notice(judged, _appended(judged, text))


class TestNotice:
    @pytest.mark.parametrize(
        ("data", "line"),
        [
            (b"## A\r\n\r\n```\r\ncode\r\n", "3"),
            (b"## A\r\rtext\r```\rcode\r", "4"),
            (b"## [[" + b"x" * 200 + b"|y]]\n\n```\ncode\n", "3"),
            # A fence the chunker sees only once the wikilink is resolved.
            (b"## A\n\n[[target|~~~]]\ncode\n", "3"),
            # The chunker scans recognised frontmatter for fences too.
            (b"---\nnote: |\n  ```\n---\n\n## A\n\ntext\n", "3"),
        ],
        ids=["crlf", "lone_cr", "long_wikilink", "wikilink_opener", "yaml_block_scalar"],
    )
    def test_the_line_is_the_chunkers(self, data, line):
        assert NOTE.findall(_note(data) or "") == [line]

    @pytest.mark.parametrize(("char", "kind"), [(b"`", "backtick"), (b"~", "tilde")])
    def test_a_long_opener_is_described_not_quoted(self, char, kind):
        note = _note(char * 1_000_000 + b"\ncode\n")

        assert note is not None and len(note) < 500, len(note or "")
        assert f"a 1000000-{kind} code fence opened at line 1" in note, note

    def test_a_balanced_file_gets_none(self):
        assert _note(b"## A\n\n```\ncode\n```\n") is None

    def test_a_file_the_markdown_chunker_does_not_read_gets_none(self):
        assert _note(b"```\ncode\n", name="day.txt") is None

    def test_an_append_of_nothing_gets_none(self):
        assert _note(b"```\ncode\n", text="") is None

    @pytest.mark.parametrize("sep", ["\n", "\r", "\x85", chr(0x2028), chr(0x2029), "\x1b"])
    def test_the_note_stays_one_line(self, sep):
        from memtomem._runtime_paths import scrub_text

        name = f"a{sep}- Entry chunks: 9.md"
        note = _note(b"```\ncode\n", name=name)

        assert note is not None and len(note.splitlines()) == 1, note
        assert sep not in note, note
        # The path as the platform spells it (``\`` on Windows), then escaped.
        assert note.startswith(f"{scrub_text(str(_judged(b'', name).source_path))}: "), note

    def test_an_exclusion_comes_before_the_note(self):
        from types import SimpleNamespace

        from memtomem.source_provenance import EXCLUDED_AFTER_APPEND_NOTICE
        from memtomem.tools.memory_mutation import append_warning

        judged = _judged(b"```\ncode\n")
        stats = SimpleNamespace(excluded_files=1, relinked_files=0)

        assert append_warning(stats, judged, _appended(judged)) == EXCLUDED_AFTER_APPEND_NOTICE


# ── every appender ───────────────────────────────────────────────────────


@pytest.fixture
async def open_day_file(bm25_only_components):
    """Today's default day file, indexed, ending inside an open fence."""
    from datetime import datetime, timezone

    comp, mem_dir = bm25_only_components
    source = mem_dir / f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}.md"
    source.write_text(OPEN, encoding="utf-8")
    await comp.index_engine.index_file(source, ingress_guarded=True)
    return comp, source


# ``mm agent share`` writes each copy to a file of its own and refuses one that already
# exists, so it never appends after a fence a file left open.
SURFACES = ("mcp_add", "mcp_batch_add", "cli_add", "shell_add", "web_add", "langgraph_add")


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_every_appender_names_the_open_fence(open_day_file, monkeypatch, capsys, surface):
    from test_excluded_target_writes import _append, click_unstyle

    comp, source = open_day_file
    capsys.readouterr()

    result = await _append(surface, comp, monkeypatch, capsys, "")

    assert "NEW ENTRY" in source.read_text(encoding="utf-8")
    if surface in ("mcp_add", "mcp_batch_add"):
        shown = result
    elif surface == "cli_add":
        assert result is None, result
        shown = capsys.readouterr().err
    elif surface == "shell_add":
        shown = click_unstyle(result)
    elif surface == "web_add":
        assert result.status_code == 200, result.text
        shown = result.json()["warning"]
    else:
        shown = result["warning"]
    assert NOTE.findall(shown) == ["5"], shown


@pytest.mark.asyncio
async def test_mm_add_json_names_the_open_fence(open_day_file, monkeypatch, capsys):
    import json

    from memtomem.cli.memory import _add
    from test_excluded_target_writes import _patch_cli_components

    comp, source = open_day_file
    _patch_cli_components(monkeypatch, comp)
    capsys.readouterr()

    # Named, so a run crossing UTC midnight still appends to the seeded file.
    await _add("NEW ENTRY", None, [], source.name, as_json=True)

    out = capsys.readouterr()
    payload = json.loads(out.out)
    assert payload["ok"] is True, payload
    assert NOTE.findall(payload["warning"]) == ["5"], payload
    assert "NEW ENTRY" in source.read_text(encoding="utf-8")
    # Log lines share stderr, so only the text warning is ruled out.
    assert "Warning:" not in out.err, out.err


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add"])
async def test_an_mcp_exclusion_takes_the_place_of_the_note(
    open_day_file, monkeypatch, capsys, surface
):
    """The MCP result builders order their notices themselves, as ``append_warning`` does."""
    from memtomem.source_provenance import EXCLUDED_AFTER_APPEND_NOTICE
    from test_excluded_target_writes import _append, _exclude_inside_the_append

    comp, _source = open_day_file
    _exclude_inside_the_append(monkeypatch, comp)

    result = await _append(surface, comp, monkeypatch, capsys, "")

    assert result.endswith(f"\n- {EXCLUDED_AFTER_APPEND_NOTICE}"), result
    assert NOTE.findall(result) == [], result


@pytest.mark.asyncio
async def test_review_approve_names_the_open_fence(open_day_file, monkeypatch, capsys):
    import json

    from memtomem.cli.review_cmd import _decide
    from memtomem.formation import propose_memory_candidate
    from test_excluded_target_writes import _patch_cli_components

    comp, source = open_day_file
    _patch_cli_components(monkeypatch, comp)
    candidate, _created = await propose_memory_candidate(
        comp.storage,
        "Decision: zqapproved fact",
        source="test",
        source_ref="ref-1",
        idempotency_key="proposal-1",
    )
    capsys.readouterr()

    await _decide(candidate["id"], "approved", "alice", "")

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["status"] == "approved", payload
    assert NOTE.findall(payload["warning"]) == ["5"], payload
    assert "zqapproved fact" in source.read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [True, False], ids=["promoted", "not_marked"])
async def test_scratch_promote_names_the_open_fence(open_day_file, monkeypatch, marked):
    from memtomem.web.routes import scratch
    from test_excluded_target_writes import _web_client

    comp, source = open_day_file
    await comp.storage.scratch_set("note", "zqpromoted")
    if not marked:

        async def _unmarked(*_args, **_kwargs) -> bool:
            return False

        monkeypatch.setattr(scratch, "_mark_promoted", _unmarked)

    async with _web_client(comp) as client:
        resp = await client.post("/api/scratch/note/promote", json={})

    assert "zqpromoted" in source.read_text(encoding="utf-8")
    if marked:
        assert resp.status_code == 200, resp.text
        assert NOTE.findall(resp.json()["warning"]) == ["5"], resp.text
    else:
        # Written but not marked promoted: the note leads the 503's detail.
        assert resp.status_code == 503, resp.text
        assert NOTE.findall(resp.json()["detail"]) == ["5"], resp.text
