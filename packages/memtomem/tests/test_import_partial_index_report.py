"""A Notion or Obsidian import reports the files it wrote but could not index (#3168).

The importers write every target, then index them one by one. The loop used to
read only ``stats.indexed_chunks``, so a file the engine refused was reported
under ``import complete``, and an ``EmbeddingPolicyChangedError`` raised when
another process restamped the policy escaped the loop before the files indexed
earlier were tagged or the session flagged. The engine's own ``current_files``
now says whether a file's stored chunks describe what it read: refusals,
including the ones that report no error, are listed as not indexed, and a
summary refresh that fails after the chunk write commits does not undo it.

The tags a call passes go on every current file, including one whose content did
not change and so indexed no chunk (#3186).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

import memtomem.config as _cfg
from helpers import StubCtx, isolate_memtomem_env
from memtomem.config import Mem2MemConfig
from memtomem.errors import EmbeddingPolicyChangedError, RetryableError, StorageError
from memtomem.indexing import engine as engine_mod
from memtomem.indexing.engine import PrivacyRejection
from memtomem.models import IndexingStats
from memtomem.server.component_factory import close_components, create_components
from memtomem.server.context import AppContext
from memtomem.server.tools import importers
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD

KINDS = ["notion", "obsidian"]
# Assembled at runtime so the literal never sits in the repository as a key.
_SECRET = "api_key=" + "AKIA" + "1234567890ABCDEF"
_GENERIC = "not indexed (unreadable, missing, or no longer a regular file)"


def _source(tmp_path: Path, kind: str, bodies: dict[str, str], tag: str = "1") -> Path:
    """An export (Notion) or vault (Obsidian) holding one page per *bodies* entry."""
    root = tmp_path / f"{kind}-source-{tag}"
    root.mkdir()
    for stem, body in bodies.items():
        uuid = stem.encode().hex().ljust(32, "0")[:32]
        name = f"{stem} {uuid}.md" if kind == "notion" else f"{stem}.md"
        (root / name).write_text(f"# {stem}\n\n{body}\n", encoding="utf-8")
    return root


def _rows(comp, name: str) -> list[tuple[str, str]]:
    """Chunk rows of the file named *name*, matched by leaf, not by a path separator."""
    rows = (
        comp.storage._get_db()
        .execute("SELECT source_file, content, tags FROM chunks ORDER BY id")
        .fetchall()
    )
    return [(content, tags) for source, content, tags in rows if Path(source).name == name]


def _hold_reasons(comp, name: str) -> list[str]:
    rows = comp.storage._get_db().execute("SELECT source_file, reason FROM held_sources").fetchall()
    return [reason for source, reason in rows if Path(source).name == name]


def _lines(result: str) -> list[str]:
    return result.split("\n")


_SESSION = "session-captured-at-start"


def _flag_spy(monkeypatch) -> list[object]:
    """Record which session the import flags; the capture answers ``_SESSION``."""
    calls: list[object] = []

    async def capture(app):
        return _SESSION

    async def spy(app, session_id):
        calls.append(session_id)

    monkeypatch.setattr(importers, "capture_session_for_untracked_write", capture)
    monkeypatch.setattr(importers, "flag_untracked_write", spy)
    return calls


def _tool(kind: str):
    return getattr(importers, f"mem_import_{kind}"), kind.capitalize()


@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_file_is_listed_and_the_import_is_not_complete(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    flags = _flag_spy(monkeypatch)
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 2048)
    src = _source(tmp_path, kind, {"Alpha": "alpha body", "Beta": "beta " * 1000})

    result = await tool(str(src), tags=["t1"], ctx=ctx)

    lines = _lines(result)
    assert lines[0] == f"{label} import incomplete: 1 of 2 written file(s) were not indexed."
    assert "- Written but not indexed: 1" in lines
    assert "  - Beta.md: file too large (0MB, max 0MB)" in lines
    alpha = _rows(comp, "Alpha.md")
    assert len(alpha) == 1
    assert f"- Chunks indexed: {len(alpha)}" in lines
    assert set(json.loads(alpha[0][1])) >= {"t1", kind, "imported"}
    assert _rows(comp, "Beta.md") == []
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_summary_failure_after_the_commit_still_counts_tags_and_flags(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    flags = _flag_spy(monkeypatch)

    async def failing_summary(*args, **kwargs):
        raise RuntimeError("summary model unavailable")

    monkeypatch.setattr("memtomem.indexing.summarizer.maybe_update_ai_summary", failing_summary)
    src = _source(tmp_path, kind, {"Alpha": "alpha body", "Beta": "beta body"})

    result = await tool(str(src), tags=["t2"], ctx=ctx)

    lines = _lines(result)
    assert lines[0] == f"{label} import complete:"
    assert "- Indexed, AI summary not refreshed: 2" in lines
    assert not any(line.startswith("- Written but not indexed") for line in lines)
    for name in ("Alpha.md", "Beta.md"):
        rows = _rows(comp, name)
        assert len(rows) == 1
        assert set(json.loads(rows[0][1])) >= {"t2", kind, "imported"}
    assert "- Chunks indexed: 2" in lines
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_an_unreadable_target_with_no_error_is_still_reported_not_indexed(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    """The engine holds an unreadable file's rows and returns no error."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    first = await tool(str(_source(tmp_path, kind, {"Alpha": "a one", "Beta": "b one"})), ctx=ctx)
    assert first.startswith(f"{label} import complete:"), first

    original_read = Path.read_text
    original_index = comp.index_engine.index_file
    original_list = comp.storage.list_chunks_by_source
    unreadable: list[str] = []
    listed: list[str] = []

    async def list_chunks_by_source(source_file, *args, **kwargs):
        listed.append(source_file.name)
        return await original_list(source_file, *args, **kwargs)

    def read_text(self, *args, **kwargs):
        if self.name in unreadable:
            raise PermissionError(13, "Permission denied", str(self))
        return original_read(self, *args, **kwargs)

    async def index_file(path, *args, **kwargs):
        # Only the engine's read fails: the importer's own write already happened.
        if path.name == "Beta.md":
            unreadable.append(path.name)
        try:
            return await original_index(path, *args, **kwargs)
        finally:
            unreadable.clear()

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    monkeypatch.setattr(comp.storage, "list_chunks_by_source", list_chunks_by_source)
    flags = _flag_spy(monkeypatch)

    result = await tool(
        str(_source(tmp_path, kind, {"Alpha": "a two", "Beta": "b two"}, tag="2")),
        tags=["second"],
        ctx=ctx,
    )

    lines = _lines(result)
    assert lines[0] == f"{label} import incomplete: 1 of 2 written file(s) were not indexed."
    assert f"  - Beta.md: {_GENERIC}" in lines
    beta = _rows(comp, "Beta.md")
    assert beta and all("b one" in content for content, _ in beta)
    assert all("second" not in json.loads(tags) for _, tags in beta)
    # A held row would refuse some writes on its own; the tag pass does not even read it.
    assert listed == ["Alpha.md"]
    alpha = _rows(comp, "Alpha.md")
    assert alpha and all("a two" in content for content, _ in alpha)
    assert all("second" in json.loads(tags) for _, tags in alpha)
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_redaction_hold_committed_before_the_refusal_flags_the_session(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    """The importer's write guard refuses a secret before writing, so the secret
    arrives in the destination between the write and the engine's read."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    first = await tool(str(_source(tmp_path, kind, {"Alpha": "clean one"})), ctx=ctx)
    assert first.startswith(f"{label} import complete:"), first

    original_index = comp.index_engine.index_file
    raised: list[PrivacyRejection] = []

    async def index_file(path, *args, **kwargs):
        path.write_text(f"# Alpha\n\n{_SECRET}\n", encoding="utf-8")
        try:
            return await original_index(path, *args, **kwargs)
        except PrivacyRejection as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    flags = _flag_spy(monkeypatch)

    result = await tool(str(_source(tmp_path, kind, {"Alpha": "clean two"}, tag="2")), ctx=ctx)

    assert [exc.held for exc in raised] == [True]
    assert "- Blocked (redaction): 1" in _lines(result)
    assert _hold_reasons(comp, "Alpha.md") == [REDACTION_BLOCKED_HOLD]
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_only_a_scope_hold_is_rendered_as_hidden(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    """Classification of the engine's scope-hold shape (#2923), stubbed: the
    importer's output root is the user base, which no project tier can claim."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    original_index = comp.index_engine.index_file

    async def index_file(path, *args, **kwargs):
        if path.name == "Beta.md":
            return IndexingStats(
                0,
                0,
                0,
                0,
                0,
                0.0,
                errors=("Beta.md: no longer registered",),
                scope_held=True,
                mutated=True,
            )
        return await original_index(path, *args, **kwargs)

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    flags = _flag_spy(monkeypatch)

    result = await tool(str(_source(tmp_path, kind, {"Beta": "b"})), ctx=ctx)

    lines = _lines(result)
    assert lines[0] == f"{label} import incomplete: 1 of 1 written file(s) were not indexed."
    assert "  - Beta.md: no longer registered — previous chunks hidden from search" in lines
    assert flags == [_SESSION]


# ---------------------------------------------------------------------------
# Tags on a re-import whose content did not change (#3186)
# ---------------------------------------------------------------------------


def _stamped(comp, name: str) -> list[tuple[str, str, set[str]]]:
    """``(id, updated_at, tags)`` per chunk of the file named *name*."""
    rows = (
        comp.storage._get_db()
        .execute("SELECT source_file, id, updated_at, tags FROM chunks ORDER BY id")
        .fetchall()
    )
    return [
        (chunk_id, updated, set(json.loads(tags)))
        for source, chunk_id, updated, tags in rows
        if Path(source).name == name
    ]


@pytest.mark.parametrize("kind", KINDS)
async def test_tags_first_passed_on_an_unchanged_reimport_are_applied(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    flags = _flag_spy(monkeypatch)
    src = _source(tmp_path, kind, {"Alpha": "alpha body"})
    await tool(str(src), ctx=ctx)
    before = _stamped(comp, "Alpha.md")
    assert before and all(tags == set() for _, _, tags in before)
    flags.clear()

    result = await tool(str(src), tags=["later"], ctx=ctx)

    lines = _lines(result)
    assert lines[0] == f"{label} import complete:"
    assert "- Chunks indexed: 0" in lines
    after = _stamped(comp, "Alpha.md")
    assert [row[:2] for row in after] == [row[:2] for row in before]
    assert all(tags == {"later", kind, "imported"} for _, _, tags in after)
    # Tags alone do not change the session's chunk set.
    assert flags == []


@pytest.mark.parametrize("kind", KINDS)
async def test_the_same_tags_passed_again_stay_on_the_chunks(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    """The index pass rewrites tags from the file, so the tag pass has to put them back."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool(kind)
    flags = _flag_spy(monkeypatch)
    src = _source(tmp_path, kind, {"Alpha": "alpha body"})
    await tool(str(src), tags=["first"], ctx=ctx)
    before = _stamped(comp, "Alpha.md")
    assert before and all(tags == {"first", kind, "imported"} for _, _, tags in before)
    flags.clear()

    result = await tool(str(src), tags=["first"], ctx=ctx)

    assert "- Chunks indexed: 0" in _lines(result)
    assert _stamped(comp, "Alpha.md") == before
    # The index pass's own metadata rewrite is what flags the session here.
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_every_chunk_of_a_long_note_is_tagged(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool(kind)
    _flag_spy(monkeypatch)
    body = "\n\n".join(f"## Section {i}\n\n" + f"word{i} " * 300 for i in range(60))
    src = _source(tmp_path, kind, {"Alpha": body})
    await tool(str(src), ctx=ctx)
    assert len(_stamped(comp, "Alpha.md")) > 50

    await tool(str(src), tags=["later"], ctx=ctx)

    rows = _stamped(comp, "Alpha.md")
    assert len(rows) > 50
    assert [i for i, (_, _, tags) in enumerate(rows) if "later" not in tags] == []


@pytest.mark.parametrize("kind", KINDS)
async def test_the_tag_pass_reads_and_writes_inside_one_writer_transaction(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    _flag_spy(monkeypatch)
    original_list = comp.storage.list_chunks_by_source
    original_update = comp.storage.update_chunk_metadata
    original_transaction = comp.storage.transaction
    events: list[str] = []
    owned: list[bool] = []

    def owns_writer() -> bool:
        return comp.storage._transaction_owner is asyncio.current_task()

    @asynccontextmanager
    async def transaction(**kwargs):
        async with original_transaction(**kwargs):
            events.append("begin")
            try:
                yield
            finally:
                events.append("end")

    async def list_chunks_by_source(*args, **kwargs):
        events.append("list")
        owned.append(owns_writer())
        return await original_list(*args, **kwargs)

    async def update_chunk_metadata(chunks):
        events.append("write")
        owned.append(owns_writer())
        return await original_update(chunks)

    monkeypatch.setattr(comp.storage, "transaction", transaction)
    monkeypatch.setattr(comp.storage, "list_chunks_by_source", list_chunks_by_source)
    monkeypatch.setattr(comp.storage, "update_chunk_metadata", update_chunk_metadata)

    result = await tool(str(_source(tmp_path, kind, {"Alpha": "alpha body"})), tags=["t4"], ctx=ctx)

    assert result.startswith(f"{label} import complete:"), result
    # The tag pass runs last: one transaction, owned by this task, holds both
    # its read and its write.
    assert events.count("list") == 1
    assert events[-4:] == ["begin", "list", "write", "end"]
    assert owned[-2:] == [True, True]


@pytest.mark.parametrize("failure", ["listing", "after_write"])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_failing_tag_pass_still_finalizes_the_committed_index_changes(
    bm25_only_components, tmp_path, monkeypatch, kind, failure
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool(kind)
    flags = _flag_spy(monkeypatch)
    src = _source(tmp_path, kind, {"Alpha": "alpha body"})
    await tool(str(src), tags=["first"], ctx=ctx)
    flags.clear()
    original_update = comp.storage.update_chunk_metadata

    async def failing_listing(*args, **kwargs):
        raise StorageError("tag pass listing failed")

    async def failing_update(chunks):
        written = await original_update(chunks)
        # The index pass writes through the same method; only the tag pass adds "imported".
        if any("imported" in c.metadata.tags for c in chunks):
            raise StorageError("tag pass write failed")
        return written

    if failure == "listing":
        monkeypatch.setattr(comp.storage, "list_chunks_by_source", failing_listing)
    else:
        monkeypatch.setattr(comp.storage, "update_chunk_metadata", failing_update)
    invalidations: list[None] = []
    original_invalidate = comp.search_pipeline.invalidate_cache

    def invalidate_cache():
        invalidations.append(None)
        return original_invalidate()

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate_cache)

    result = await tool(str(src), tags=["first"], ctx=ctx)

    assert result.startswith("Error"), result
    assert "tag pass" in result
    assert invalidations
    assert flags == [_SESSION]
    # The index pass committed its rewrite; the tag pass's own write rolled back.
    assert [tags for _, _, tags in _stamped(comp, "Alpha.md")] == [set()]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_note_that_carries_every_tag_itself_is_not_rewritten(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool(kind)
    _flag_spy(monkeypatch)
    original_update = comp.storage.update_chunk_metadata
    changed: list[int] = []

    async def update_chunk_metadata(chunks):
        changed.append(await original_update(chunks))
        return changed[-1]

    monkeypatch.setattr(comp.storage, "update_chunk_metadata", update_chunk_metadata)
    src = _source(tmp_path, kind, {"Alpha": f"> tags: [own, {kind}, imported]\n\nalpha body"})

    await tool(str(src), tags=["own"], ctx=ctx)

    assert [tags for _, _, tags in _stamped(comp, "Alpha.md")] == [{"own", kind, "imported"}]
    assert changed == [0]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_reimport_rewrites_a_tags_object_whose_keys_are_the_tags(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool(kind)
    _flag_spy(monkeypatch)
    # The note carries every tag the pass adds, so the index pass sees no drift
    # in the object's keys and leaves the row for the tag pass.
    src = _source(tmp_path, kind, {"Alpha": f"> tags: [own, {kind}, imported]\n\nalpha body"})
    await tool(str(src), tags=["own"], ctx=ctx)
    (original,) = await comp.storage.recall_chunks(tag_filter="own")
    db = comp.storage._get_db()
    db.execute(
        "UPDATE chunks SET tags=? WHERE id=?",
        (json.dumps(dict.fromkeys(["own", kind, "imported"], 1)), str(original.id)),
    )
    db.commit()
    assert await comp.storage.recall_chunks(tag_filter="own") == []

    await tool(str(src), tags=["own"], ctx=ctx)

    recalled = await comp.storage.recall_chunks(tag_filter="own")
    assert [(chunk.id, set(chunk.metadata.tags)) for chunk in recalled] == [
        (original.id, {"own", kind, "imported"})
    ]


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("swap", ["after_index", "before_listing"])
@pytest.mark.parametrize("kind", KINDS)
async def test_the_tag_pass_does_not_follow_a_target_replaced_by_a_link(
    bm25_only_components, tmp_path, monkeypatch, kind, swap
):
    """``index_file`` reported the file current; the leaf is a link by tag time."""
    comp, mem_dir = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    _flag_spy(monkeypatch)
    other = mem_dir / "Other.md"
    other.write_text("# Other\n\nanother note\n", encoding="utf-8")
    await comp.index_engine.index_file(other)
    src = _source(tmp_path, kind, {"Alpha": "alpha body"})
    await tool(str(src), ctx=ctx)
    alpha = next(mem_dir.rglob("Alpha.md"))
    swapped: list[str] = []

    def replace_with_link() -> None:
        alpha.unlink()
        alpha.symlink_to(other)
        swapped.append(swap)

    if swap == "after_index":
        original_index = comp.index_engine.index_file

        async def index_file(path, *args, **kwargs):
            stats = await original_index(path, *args, **kwargs)
            replace_with_link()
            return stats

        monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    else:
        original_list = comp.storage.list_chunks_by_source

        async def list_chunks_by_source(*args, **kwargs):
            replace_with_link()
            return await original_list(*args, **kwargs)

        monkeypatch.setattr(comp.storage, "list_chunks_by_source", list_chunks_by_source)

    result = await tool(str(src), tags=["later"], ctx=ctx)

    assert result.startswith(f"{label} import complete:"), result
    assert swapped == [swap]
    assert [tags for _, _, tags in _stamped(comp, "Other.md")] == [set()]
    # A link seen before the lookup gets no tags; one that arrives after it
    # leaves the tags on the rows of the file that was indexed.
    expected = set() if swap == "after_index" else {"later", kind, "imported"}
    assert [tags for _, _, tags in _stamped(comp, "Alpha.md")] == [expected]


# ---------------------------------------------------------------------------
# A policy restamp by another process during the import
# ---------------------------------------------------------------------------


class _DenseEmbedder:
    """Deterministic 1024-d vectors, so chunk writes reach the policy fence."""

    dimension = 1024
    model_name = "bge-m3"

    async def embed_texts(self, texts: Sequence[str], **_kwargs) -> list[list[float]]:
        return [[0.1] * 1024 for _ in texts]

    async def embed_query(self, query: str) -> list[float]:
        return [0.1] * 1024

    async def close(self) -> None:
        pass


@pytest.fixture
async def dense_components(tmp_path, monkeypatch):
    isolate_memtomem_env(monkeypatch)
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "dense.db"
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.provider = "onnx"
    config.embedding.model = "bge-m3"
    config.embedding.dimension = 1024
    monkeypatch.setattr(_cfg, "load_config_overrides", lambda c: None)
    monkeypatch.setattr(_cfg, "load_config_d", lambda c: None)
    monkeypatch.setattr("memtomem.runtime.components.create_embedder", lambda c: _DenseEmbedder())
    comp = await create_components(config)
    try:
        yield comp
    finally:
        await close_components(comp)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_policy_restamp_mid_import_finalizes_the_files_indexed_before_it(
    dense_components, tmp_path, monkeypatch, kind
):
    comp = dense_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    assert comp.storage.embedding_mismatch is None
    db_path = comp.config.storage.sqlite_path

    original_index = comp.index_engine.index_file
    order: list[str] = []
    raised: list[type[BaseException]] = []

    async def index_file(path, *args, **kwargs):
        order.append(path.name)
        if len(order) == 2:
            # Another process adopts a different policy: a separate connection.
            with sqlite3.connect(db_path) as other:
                other.execute(
                    "UPDATE _memtomem_meta SET value='restamped-elsewhere' "
                    "WHERE key='embedding_policy_fingerprint'"
                )
        try:
            return await original_index(path, *args, **kwargs)
        except BaseException as exc:
            raised.append(type(exc))
            raise

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    invalidations: list[None] = []
    original_invalidate = comp.search_pipeline.invalidate_cache

    def invalidate_cache():
        invalidations.append(None)
        return original_invalidate()

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate_cache)
    flags = _flag_spy(monkeypatch)
    src = _source(tmp_path, kind, {"Alpha": "alpha", "Beta": "beta", "Gamma": "gamma"})

    result = await tool(str(src), tags=["t3"], ctx=ctx)

    assert len(order) == 3
    assert raised == [EmbeddingPolicyChangedError]
    lines = _lines(result)
    assert lines[0] == f"{label} import incomplete: 2 of 3 written file(s) were not indexed."
    first, later = order[0], order[1:]
    rows = _rows(comp, first)
    assert rows and all({"t3", kind, "imported"} <= set(json.loads(tags)) for _, tags in rows)
    for name in later:
        assert _rows(comp, name) == []
        assert any(line.startswith(f"  - {name}: ") for line in lines), name
    mismatch = comp.storage.embedding_mismatch
    assert mismatch is not None and mismatch["policy_mismatch"] is True
    assert comp.storage._get_db().in_transaction is False
    assert invalidations and flags == [_SESSION]


# ---------------------------------------------------------------------------
# The engine signal
# ---------------------------------------------------------------------------


async def test_current_files_marks_only_the_returns_whose_rows_describe_the_file(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    target = mem_dir / "note.md"

    target.write_text("# Note\n\nfirst body\n", encoding="utf-8")
    written = await engine.index_file(target)
    assert (written.current_files, written.indexed_chunks) == (1, 1)

    unchanged = await engine.index_file(target)
    assert (unchanged.current_files, unchanged.indexed_chunks) == (1, 0)

    async def failing_summary(*args, **kwargs):
        raise RuntimeError("summary model unavailable")

    with monkeypatch.context() as m:
        m.setattr("memtomem.indexing.summarizer.maybe_update_ai_summary", failing_summary)
        target.write_text("# Note\n\nsecond body\n", encoding="utf-8")
        summary_failed = await engine.index_file(target)
    assert summary_failed.current_files == 1
    assert summary_failed.errors == ("AI summary refresh failed: summary model unavailable",)

    target.write_text("", encoding="utf-8")
    emptied = await engine.index_file(target)
    assert (emptied.current_files, emptied.deleted_chunks) == (1, 1)

    with monkeypatch.context() as m:
        m.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 4)
        target.write_text("# Note\n\nthird body\n", encoding="utf-8")
        too_large = await engine.index_file(target)
    assert too_large.current_files == 0 and too_large.errors

    original_read = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self == target:
            raise PermissionError(13, "Permission denied", str(self))
        return original_read(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", unreadable)
        held = await engine.index_file(target)
    assert held.current_files == 0 and held.errors == ()


# ---------------------------------------------------------------------------
# Any other per-file exception (#3185)
# ---------------------------------------------------------------------------


def _raise_on(comp, monkeypatch, failures: dict[int, BaseException], *, after_write=False):
    """Make the n-th ``index_file`` call (1-based) raise; return the names in call order.

    With ``after_write`` the real index runs first, so the file's rows are
    written when the exception arrives.
    """
    original_index = comp.index_engine.index_file
    order: list[str] = []

    async def index_file(path, *args, **kwargs):
        order.append(path.name)
        exc = failures.get(len(order))
        if exc is not None and not after_write:
            raise exc
        stats = await original_index(path, *args, **kwargs)
        if exc is not None:
            raise exc
        return stats

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    return order


def _invalidation_spy(comp, monkeypatch) -> list[None]:
    calls: list[None] = []
    original = comp.search_pipeline.invalidate_cache

    def invalidate_cache():
        calls.append(None)
        return original()

    monkeypatch.setattr(comp.search_pipeline, "invalidate_cache", invalidate_cache)
    return calls


def _retry_line(result: str, count: int, namespace: str, source_noun: str) -> str:
    output = next(line for line in _lines(result) if line.startswith("- Output: "))
    output_dir = output.removeprefix("- Output: ")
    return (
        f"- Retryable: {count} — re-index each file marked (retryable) with "
        f'mem_index(path="{output_dir}/<file>", namespace="{namespace}"). Importing again '
        f"would rewrite it from the {source_noun}, and mem_index does not re-apply this "
        "import's tags."
    )


_RACE = "Source changed while indexing; retry latest generation"
_NOUN = {"notion": "export", "obsidian": "vault"}


@pytest.mark.parametrize("kind", KINDS)
async def test_a_retryable_failure_mid_import_finalizes_and_indexes_the_rest(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    order = _raise_on(comp, monkeypatch, {2: RetryableError(_RACE)})
    invalidations = _invalidation_spy(comp, monkeypatch)
    flags = _flag_spy(monkeypatch)
    src = _source(tmp_path, kind, {"Alpha": "alpha", "Beta": "beta", "Gamma": "gamma"})

    result = await tool(str(src), namespace="imports", tags=["t"], ctx=ctx)

    assert len(order) == 3
    first, failed, last = order
    lines = _lines(result)
    assert lines[0] == (
        f"{label} import incomplete: indexing of 1 of 3 written file(s) could not be confirmed."
    )
    assert f"  - {failed}: {_RACE} (retryable)" in lines
    assert _retry_line(result, 1, "imports", _NOUN[kind]) in lines
    for name in (first, last):
        rows = _rows(comp, name)
        assert rows and all({"t", kind, "imported"} <= set(json.loads(t)) for _, t in rows), name
    assert _rows(comp, failed) == []
    assert invalidations
    assert flags == [_SESSION]


@pytest.mark.parametrize("signal", ["timeout", "returned"])
async def test_the_engine_retry_signals_mark_an_entry_retryable(
    bm25_only_components, tmp_path, monkeypatch, signal
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool("notion")
    if signal == "timeout":
        _raise_on(comp, monkeypatch, {1: TimeoutError("sidecar lock not acquired")})
    else:

        async def index_file(path, *args, **kwargs):
            return IndexingStats(
                0,
                0,
                0,
                0,
                0,
                0.0,
                errors=(f"{path.name}: store busy",),
                retryable_errors=(f"{path.name}: store busy",),
            )

        monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    _flag_spy(monkeypatch)

    result = await tool(str(_source(tmp_path, "notion", {"Alpha": "a"})), ctx=ctx)

    reason = "sidecar lock not acquired" if signal == "timeout" else "store busy"
    assert f"  - Alpha.md: {reason} (retryable)" in _lines(result)
    assert _retry_line(result, 1, "notion", "export") in _lines(result)


@pytest.mark.parametrize("error", [StorageError, EmbeddingPolicyChangedError])
async def test_a_failure_shows_the_public_message_only(
    bm25_only_components, tmp_path, monkeypatch, error
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool("notion")
    private = "connect to sqlite:///home/user/private.db failed"
    _raise_on(comp, monkeypatch, {1: error(private, public_message="store unavailable")})
    _flag_spy(monkeypatch)

    result = await tool(str(_source(tmp_path, "notion", {"Alpha": "a"})), ctx=ctx)

    lines = _lines(result)
    assert "  - Alpha.md: store unavailable" in lines
    assert private not in result
    # A policy restamp refuses before writing, so it stays a definite refusal.
    certain = error is EmbeddingPolicyChangedError
    assert ("- Written but not indexed: 1" in lines) is certain
    assert ("- Written, indexing not confirmed: 1" in lines) is not certain


@pytest.mark.parametrize("kind", KINDS)
async def test_an_unexpected_failure_alone_still_flags_the_session(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    _raise_on(comp, monkeypatch, {1: RuntimeError("boom")})
    flags = _flag_spy(monkeypatch)

    result = await tool(str(_source(tmp_path, kind, {"Alpha": "a"})), ctx=ctx)

    lines = _lines(result)
    assert lines[0] == (
        f"{label} import incomplete: indexing of 1 of 1 written file(s) could not be confirmed."
    )
    assert "  - Alpha.md: internal error (RuntimeError: boom)" in lines
    assert "(retryable)" not in result
    assert not any(line.startswith("- Retryable") for line in lines)
    assert flags == [_SESSION]


@pytest.mark.parametrize("kind", KINDS)
async def test_a_failure_after_the_write_is_not_reported_as_not_indexed(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    """The rows were written before the exception: nothing says they were not."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, label = _tool(kind)
    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 2048)
    src = _source(tmp_path, kind, {"Alpha": "alpha", "Beta": "beta " * 1000})
    original_index = comp.index_engine.index_file

    async def index_file(path, *args, **kwargs):
        stats = await original_index(path, *args, **kwargs)
        if path.name == "Alpha.md":
            raise RuntimeError("late")
        return stats

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    _flag_spy(monkeypatch)

    result = await tool(str(src), ctx=ctx)

    lines = _lines(result)
    assert lines[0] == (
        f"{label} import incomplete: 1 of 2 written file(s) were not indexed; "
        "indexing of 1 could not be confirmed."
    )
    assert "- Written but not indexed: 1" in lines
    assert "  - Beta.md: file too large (0MB, max 0MB)" in lines
    assert "- Written, indexing not confirmed: 1" in lines
    assert "  - Alpha.md: internal error (RuntimeError: late)" in lines
    assert (
        "  The index may or may not hold the new chunks of these files; "
        "re-indexing a file settles it."
    ) in lines
    assert _rows(comp, "Alpha.md")


async def test_a_retryable_entry_past_the_display_cap_is_still_named(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool("notion")
    failures: dict[int, BaseException] = {i: RuntimeError(f"e{i}") for i in range(1, 6)}
    failures[6] = RetryableError(_RACE)
    order = _raise_on(comp, monkeypatch, failures)
    _flag_spy(monkeypatch)
    bodies = {f"N{i}": f"body {i}" for i in range(1, 7)}

    result = await tool(str(_source(tmp_path, "notion", bodies)), ctx=ctx)

    lines = _lines(result)
    assert len(order) == 6
    assert lines[0] == (
        "Notion import incomplete: indexing of 6 of 6 written file(s) could not be confirmed."
    )
    assert f"  - {order[5]}: {_RACE} (retryable)" in lines
    assert "  - … and 1 more" in lines
    assert _retry_line(result, 1, "notion", "export") in lines


def _entries(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("  - ") and not line.startswith("  - …")]


async def test_one_cap_covers_both_lists_and_keeps_the_retryable_file(
    bm25_only_components, tmp_path, monkeypatch
):
    """Five definite refusals and one raised retryable failure name five files, not six."""
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool("notion")
    order: list[str] = []

    async def index_file(path, *args, **kwargs):
        order.append(path.name)
        if len(order) == 6:
            raise RetryableError(_RACE)
        return IndexingStats(0, 0, 0, 0, 0, 0.0, errors=(f"{path.name}: refused",))

    monkeypatch.setattr(comp.index_engine, "index_file", index_file)
    _flag_spy(monkeypatch)
    bodies = {f"N{i}": f"body {i}" for i in range(1, 7)}

    result = await tool(str(_source(tmp_path, "notion", bodies)), ctx=ctx)

    lines = _lines(result)
    assert len(order) == 6
    definite_at = lines.index("- Written but not indexed: 5")
    unconfirmed_at = lines.index("- Written, indexing not confirmed: 1")
    assert _entries(lines[definite_at:unconfirmed_at]) == [
        f"  - {name}: refused" for name in order[:4]
    ]
    assert "  - … and 1 more" in lines[definite_at:unconfirmed_at]
    assert _entries(lines[unconfirmed_at:]) == [f"  - {order[5]}: {_RACE} (retryable)"]
    assert len(_entries(lines)) == 5


async def test_the_retryable_count_covers_the_files_the_cap_leaves_out(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, _ = bm25_only_components
    ctx = StubCtx(AppContext.from_components(comp))
    tool, _label = _tool("notion")
    _raise_on(comp, monkeypatch, {i: RetryableError(_RACE) for i in range(1, 7)})
    _flag_spy(monkeypatch)
    bodies = {f"N{i}": f"body {i}" for i in range(1, 7)}

    result = await tool(str(_source(tmp_path, "notion", bodies)), ctx=ctx)

    lines = _lines(result)
    assert len(_entries(lines)) == 5
    assert all(line.endswith(" (retryable)") for line in _entries(lines))
    assert "  - … and 1 more" in lines
    assert _retry_line(result, 6, "notion", "export") in lines
