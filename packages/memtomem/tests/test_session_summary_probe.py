"""The session-summary lookup skips the FTS ladder when there is no summary (#3331).

FTS5 matches the whole store before the namespace predicate applies, so a long
query did most of that work even with no ``archive:session:*`` row to find.
``bm25_search(probe_namespace=True)`` asks for a visible row first. Real SQLite.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from memtomem.config import SearchConfig, SessionSummaryConfig
from memtomem.models import Chunk, ChunkMetadata, NamespaceFilter
from memtomem.search import pipeline as pipeline_module
from memtomem.search.pipeline import SearchPipeline
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD

pytestmark = pytest.mark.asyncio

DIM = 1024
ROOT_P = Path("/projects/p")
ROOT_Q = Path("/projects/q")
QUERY = "zephyr rollout"
ARCHIVE = NamespaceFilter(pattern="archive:session:*")
# ``tokenize_for_fts`` passes NUL through and FTS5 reads it as the end of the string.
UNPARSABLE = "a\x00"


class _Embedder:
    dimension = DIM
    model_name = "none"

    async def embed_query(self, query: str) -> list[float]:
        return [0.1] * DIM


def _chunk(source: Path, content: str, *, namespace="default", scope="user", root=None) -> Chunk:
    return Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=source, namespace=namespace, scope=scope, project_root=root
        ),
        content_hash=f"hash-{uuid4().hex}",
        embedding=[0.1] * DIM,
    )


def _summary(base: Path, **kwargs) -> Chunk:
    kwargs.setdefault("namespace", "archive:session:s1")
    return _chunk(base / "summary.md", f"{QUERY} session summary", **kwargs)


@pytest.fixture
async def store(bm25_only_components, tmp_path):
    comp, _ = bm25_only_components
    await comp.storage.upsert_chunks([_chunk(tmp_path / "note.md", f"{QUERY} note")])
    return comp.storage, tmp_path


@pytest.fixture
def statements(store) -> Iterator[list[str]]:
    """Every statement run on the writer or a pooled reader."""
    storage, _ = store
    connections = [storage._get_db(), *storage._read_pool]
    assert len(connections) > 1, "the pool is idle here, so every reader is in it"
    seen: list[str] = []
    for db in connections:
        db.set_trace_callback(seen.append)
    yield seen
    for db in connections:
        db.set_trace_callback(None)


def _probes(statements: list[str]) -> int:
    return sum("CROSS JOIN" in s for s in statements)


def _matches(statements: list[str]) -> int:
    return sum("chunks_fts MATCH" in s for s in statements)


def _pipeline(storage) -> SearchPipeline:
    return SearchPipeline(
        storage=storage,
        embedder=_Embedder(),
        config=SearchConfig(enable_bm25=True, enable_dense=False),
        session_summary_config=SessionSummaryConfig(expansion_score_threshold=0.0),
    )


async def _lookup(storage, query: str = QUERY, **kwargs) -> set[str]:
    return await _pipeline(storage)._session_summary_boost_sources(query, **kwargs)


async def test_no_summary_means_no_match_statement(store, statements):
    storage, _ = store

    assert await _lookup(storage) == set()

    assert (_probes(statements), _matches(statements)) == (1, 0)


async def test_another_projects_summary_does_not_run_the_match(store, statements):
    storage, base = store
    await storage.upsert_chunks([_summary(base, scope="project_local", root=ROOT_Q)])
    statements.clear()

    await _lookup(storage, project_context_root=ROOT_P)
    assert (_probes(statements), _matches(statements)) == (1, 0)

    statements.clear()
    await _lookup(storage, project_context_root=ROOT_Q)
    assert (_probes(statements), _matches(statements)) == (1, 1)


async def test_a_held_summary_does_not_run_the_match(store, statements):
    storage, base = store
    summary = _summary(base)
    await storage.upsert_chunks([summary])
    statements.clear()
    await _lookup(storage)
    assert (_probes(statements), _matches(statements)) == (1, 1)

    assert await storage.hold_source(summary.metadata.source_file, REDACTION_BLOCKED_HOLD)
    statements.clear()
    await _lookup(storage)
    assert (_probes(statements), _matches(statements)) == (1, 0)


@pytest.mark.parametrize("namespace", ["archive:session:s1", "Archive:Session:x"])
async def test_an_existing_summary_still_rescues(store, namespace):
    """The probe reads namespaces as the lookup does: LIKE ignores ASCII case."""
    storage, base = store
    summary = _summary(base, namespace=namespace)
    target = _chunk(base / "target.md", f"{QUERY} target")
    await _link(storage, summary, target)

    results, _ = await _pipeline(storage).search(QUERY, top_k=10, record=False)

    flagged = {r.chunk.id for r in results if r.via_session_summary}
    assert flagged == {target.id}


async def test_a_transaction_owner_probes_what_the_lookup_reads(store):
    """The owner's uncommitted rename is invisible to both statements."""
    storage, base = store
    summary = _summary(base)
    await storage.upsert_chunks([summary])

    async with storage.transaction():
        await storage.rename_namespace("archive:session:s1", "other")
        assert await storage.count_chunks_by_ns_prefix(["archive:session:"]) == 0
        hits = await storage.bm25_search(QUERY, namespace_filter=ARCHIVE, probe_namespace=True)

    assert [h.chunk.id for h in hits] == [summary.id]


async def test_the_probe_is_opt_in(store, statements):
    """A search pinned to the same namespace keeps its errors and statements."""
    storage, _ = store

    assert await storage.bm25_search(QUERY, namespace_filter=ARCHIVE) == []
    assert _probes(statements) == 0
    assert _matches(statements) > 0

    with pytest.raises(sqlite3.OperationalError):
        await storage.bm25_search(UNPARSABLE, namespace_filter=ARCHIVE)


async def _link(storage, summary: Chunk, target: Chunk) -> None:
    await storage.upsert_chunks([summary, target])
    await storage.add_chunk_link(
        source_id=summary.id,
        target_id=target.id,
        link_type="summarizes",
        namespace_target="default",
    )


async def test_only_the_summary_lookup_probes(store, monkeypatch):
    """Read off the arguments: a filter that names no namespace issues no probe
    statement, so a stray opt-in on the primary leg would not show in the SQL."""
    storage, base = store
    await _link(storage, _summary(base), _chunk(base / "target.md", f"{QUERY} target"))
    real = storage.bm25_search
    calls: list[tuple[str, bool]] = []

    async def spy(*args, **kwargs):
        namespace, metadata = kwargs.get("namespace_filter"), kwargs.get("metadata_filter")
        if metadata is not None and metadata.source_exact:
            leg = "rescue"
        else:
            leg = "archive" if namespace == ARCHIVE else "primary"
        calls.append((leg, kwargs.get("probe_namespace", False)))
        return await real(*args, **kwargs)

    monkeypatch.setattr(storage, "bm25_search", spy)

    await _pipeline(storage).search(QUERY, top_k=10, record=False)
    assert calls == [("primary", False), ("archive", True), ("rescue", False)]

    calls.clear()
    await _pipeline(storage).search(QUERY, top_k=10, namespace="archive:session:*", record=False)
    assert calls == [("archive", False)]


async def test_an_unparsable_query_is_a_rescue_failure_only_with_a_summary(store, monkeypatch):
    """Dense only, where ``rescue_failed`` is the only degradation flag this query
    sets, and so decides whether a quality replay counts the case."""
    monkeypatch.setattr(pipeline_module, "_RESCUE_WARNED", set())
    storage, base = store
    pipeline = SearchPipeline(
        storage=storage,
        embedder=_Embedder(),
        config=SearchConfig(enable_bm25=False, enable_dense=True),
        session_summary_config=SessionSummaryConfig(expansion_score_threshold=0.0),
    )

    async def rescue_failed() -> bool:
        results, stats = await pipeline.search(UNPARSABLE, top_k=10, record=False)
        assert results
        assert (stats.bm25_error, stats.dense_error) == (None, None)
        return stats.rescue_failed

    assert await rescue_failed() is False

    await storage.upsert_chunks([_summary(base)])
    assert await rescue_failed() is True
