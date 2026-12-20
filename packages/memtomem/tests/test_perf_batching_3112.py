"""Regression tests for #3112: /api/sources pagination, batched SQL, off-loop stat()."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.errors import StorageError
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.storage.orphan_detect import OrphanScanResult, hold_orphans
from memtomem.tools.bundle_format import BUNDLE_FORMAT
from memtomem.tools.entity_sync import sync_entities_for_chunks
from memtomem.tools.export_import import BUNDLE_VERSION, _chunk_to_dict, import_chunks
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured
from memtomem.web.routes import sources as sources_route

pytestmark = pytest.mark.usefixtures("cwd_outside_checkout")


def _make_chunk(content: str, *, source: Path, chunk_id: UUID | None = None) -> Chunk:
    return Chunk(
        id=chunk_id or uuid4(),
        content=content,
        embedding=None,
        metadata=ChunkMetadata(
            source_file=source,
            start_line=1,
            end_line=3,
            chunk_type=ChunkType.RAW_TEXT,
            namespace="default",
            heading_hierarchy=("# Heading",),
        ),
    )


def _wire_app(components):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(components, name))
    app.dependency_overrides[require_configured] = lambda: None
    return app


def _trace_commits(storage) -> tuple[list[str], object]:
    """Attach a SQLite trace callback that records COMMIT statements."""
    commits: list[str] = []
    db = storage._get_db()
    db.set_trace_callback(
        lambda sql: commits.append(sql) if sql.strip().upper() == "COMMIT" else None
    )
    return commits, db


@pytest.mark.asyncio
async def test_get_source_summaries_paths_filter_and_batching(bm25_only_components, tmp_path: Path):
    comp, _ = bm25_only_components
    storage = comp.storage
    files = []
    for i in range(4):
        p = (tmp_path / f"doc_{i}.md").resolve()
        p.write_text(f"# Title {i}\n\nBody {i}.\n", encoding="utf-8")
        await storage.upsert_chunks([_make_chunk(f"Body {i}.", source=p)])
        files.append(p)

    # Hold one requested path to verify visibility still applies with paths=.
    await storage.hold_source(files[2], "scan_missing", as_stored=True)

    got = await storage.get_source_summaries(paths=[str(files[0]), str(files[2])])
    assert set(got) == {str(files[0])}

    # Empty paths short-circuits without touching SQLite.
    called = False
    orig_run = storage._run_read_in_thread

    async def _spy_read(db, fn):
        nonlocal called
        called = True
        return await orig_run(db, fn)

    storage._run_read_in_thread = _spy_read  # type: ignore[method-assign]
    try:
        assert await storage.get_source_summaries(paths=[]) == {}
        assert called is False
    finally:
        storage._run_read_in_thread = orig_run  # type: ignore[method-assign]

    # Over SQLite's 500-item batch size still works cleanly.
    # One existing source in the first batch and one past index 500, so a
    # second batch that is dropped fails this.
    many = [str(files[1])] + [f"/nonexistent/{i}.md" for i in range(600)] + [str(files[3])]
    got_many = await storage.get_source_summaries(paths=many)
    assert set(got_many) == {str(files[1]), str(files[3])}


@pytest.mark.asyncio
async def test_list_sources_paginates_before_stat_summaries_and_derive(
    bm25_only_components, tmp_path: Path, monkeypatch
):
    comp, _ = bm25_only_components
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir(exist_ok=True)
    comp.config.indexing.memory_dirs = [str(mem_dir)]

    paths = []
    for i in range(6):
        p = (mem_dir / f"note_{i:02d}.md").resolve()
        p.write_text(f"# Note {i}\n\nContent {i}.\n", encoding="utf-8")
        await comp.storage.upsert_chunks([_make_chunk(f"Content {i}.", source=p)])
        paths.append(p)

    # Spy on get_source_summaries, stat_file_sizes, _derive_summary, and to_thread.
    seen_summary_paths: list[list[str] | None] = []
    orig_get_summaries = comp.storage.get_source_summaries

    async def _spy_summaries(*, paths=None):
        seen_summary_paths.append(list(paths) if paths is not None else None)
        return await orig_get_summaries(paths=paths)

    monkeypatch.setattr(comp.storage, "get_source_summaries", _spy_summaries)

    stat_calls: list[tuple[list[str], bool]] = []

    from memtomem.web import source_visibility

    orig_stat = source_visibility.stat_file_sizes
    in_thread_flags: list[bool] = []

    orig_to_thread = asyncio.to_thread

    async def _spy_to_thread(fn, *args, **kwargs):
        if fn is _spy_stat:
            in_thread_flags.append(True)
        return await orig_to_thread(fn, *args, **kwargs)

    def _spy_stat(target_paths):
        stat_calls.append(([str(p) for p in target_paths], True))
        return orig_stat(target_paths)

    monkeypatch.setattr(sources_route, "stat_file_sizes", _spy_stat)
    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)

    derived_contents: list[str] = []
    orig_derive = sources_route._derive_summary

    def _spy_derive(hh, content):
        derived_contents.append(content)
        return orig_derive(hh, content)

    monkeypatch.setattr(sources_route, "_derive_summary", _spy_derive)

    app = _wire_app(comp)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/sources", params={"limit": 2, "offset": 2})
        empty_resp = await client.get("/api/sources", params={"limit": 2, "offset": 50})

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 6
    assert [s["path"] for s in payload["sources"]] == [str(paths[2]), str(paths[3])]
    assert all(s["file_size"] is not None for s in payload["sources"])

    # Only the 2 sliced page paths were queried, stat()'d (off-loop), and derived.
    assert seen_summary_paths == [[str(paths[2]), str(paths[3])]]
    assert stat_calls == [([str(paths[2]), str(paths[3])], True)]
    assert in_thread_flags == [True]
    assert len(derived_contents) == 2

    # Empty page skips summaries and stat altogether.
    assert empty_resp.status_code == 200
    assert empty_resp.json()["sources"] == []
    assert len(seen_summary_paths) == 1
    assert len(stat_calls) == 1


@pytest.mark.asyncio
async def test_get_stats_offloads_stat_file_sizes(
    bm25_only_components, tmp_path: Path, monkeypatch
):
    from memtomem.web.routes import system as system_route

    comp, _ = bm25_only_components
    p = (tmp_path / "home_note.md").resolve()
    p.write_text("# Home\n\nBody.\n", encoding="utf-8")
    await comp.storage.upsert_chunks([_make_chunk("Body.", source=p)])

    offloaded: list[list[str]] = []
    orig_to_thread = asyncio.to_thread

    async def _spy_to_thread(fn, *args, **kwargs):
        if fn is system_route.stat_file_sizes:
            offloaded.append([str(x) for x in args[0]])
        return await orig_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)

    app = _wire_app(comp)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/stats")

    assert resp.status_code == 200
    assert offloaded == [[str(p)]]
    assert resp.json()["home_total_source_size"] == p.stat().st_size


@pytest.mark.asyncio
async def test_sync_entities_for_chunks_batches_into_single_commit(
    bm25_only_components, tmp_path: Path
):
    comp, _ = bm25_only_components
    storage = comp.storage

    chunks = [
        _make_chunk(
            f"Using Python 3.12 with FastAPI and Redis in service_{i}.py.",
            source=tmp_path / f"e_{i}.md",
        )
        for i in range(6)
    ]
    # Include chunks whose new content extracts to no entities (must clear prior rows).
    bare_chunks = [
        _make_chunk("plain lowercase prose with no named entities", source=tmp_path / f"b_{i}.md")
        for i in range(3)
    ]
    all_chunks = chunks + bare_chunks
    await storage.upsert_chunks(all_chunks)
    for bc in bare_chunks:
        await storage.upsert_entities(
            str(bc.id),
            [{"entity_type": "tool", "entity_value": "StaleEntity", "confidence": 1.0}],
        )

    commits, db = _trace_commits(storage)
    try:
        written = await sync_entities_for_chunks(storage, all_chunks, enabled=True)
    finally:
        db.set_trace_callback(None)

    assert len(commits) == 1
    assert written > 0
    for c in chunks:
        assert await storage.get_entities_for_chunk(str(c.id))
    for bc in bare_chunks:
        assert await storage.get_entities_for_chunk(str(bc.id)) == []


@pytest.mark.asyncio
async def test_sync_entities_for_chunks_composes_inside_outer_transaction(
    bm25_only_components, tmp_path: Path
):
    comp, _ = bm25_only_components
    storage = comp.storage
    c1 = _make_chunk("Using PostgreSQL and Docker together.", source=tmp_path / "txn1.md")
    c2 = _make_chunk("Using Kubernetes and Prometheus.", source=tmp_path / "txn2.md")
    await storage.upsert_chunks([c1, c2])

    commits, db = _trace_commits(storage)
    try:
        with pytest.raises(RuntimeError, match="abort"):
            async with storage.transaction():
                written = await sync_entities_for_chunks(storage, [c1, c2], enabled=True)
                assert commits == []
                assert written > 0
                in_txn_rows = db.execute(
                    "SELECT chunk_id, entity_value FROM chunk_entities WHERE chunk_id IN (?, ?)",
                    (str(c1.id), str(c2.id)),
                ).fetchall()
                assert {r[0] for r in in_txn_rows} == {str(c1.id), str(c2.id)}
                assert len(in_txn_rows) == written
                raise RuntimeError("abort")
    finally:
        db.set_trace_callback(None)

    assert await storage.get_entities_for_chunk(str(c1.id)) == []
    assert await storage.get_entities_for_chunk(str(c2.id)) == []


@pytest.mark.asyncio
async def test_replace_entities_batch_last_entry_wins_on_duplicate_chunk_ids(
    bm25_only_components, tmp_path: Path
):
    comp, _ = bm25_only_components
    storage = comp.storage
    c1 = _make_chunk("Chunk 1", source=tmp_path / "dup1.md")
    c2 = _make_chunk("Chunk 2", source=tmp_path / "dup2.md")
    await storage.upsert_chunks([c1, c2])
    await storage.upsert_entities(
        str(c1.id),
        [{"entity_type": "tool", "entity_value": "PriorEntity", "confidence": 1.0}],
    )

    # A trailing empty list clears the chunk instead of keeping the earlier entry.
    written = await storage.replace_entities_batch(
        [
            (str(c1.id), [{"entity_type": "tool", "entity_value": "FirstEntity"}]),
            (str(c2.id), [{"entity_type": "tool", "entity_value": "KeptEntity"}]),
            (str(c1.id), []),
        ]
    )
    assert written == 1
    assert await storage.get_entities_for_chunk(str(c1.id)) == []
    c2_rows = await storage.get_entities_for_chunk(str(c2.id))
    assert [r["entity_value"] for r in c2_rows] == ["KeptEntity"]

    # Repeated non-empty entries replace rather than merge.
    written2 = await storage.replace_entities_batch(
        [
            (str(c2.id), [{"entity_type": "tool", "entity_value": "OldReplacement"}]),
            (str(c2.id), [{"entity_type": "tool", "entity_value": "FinalEntity"}]),
        ]
    )
    assert written2 == 1
    c2_rows_after = await storage.get_entities_for_chunk(str(c2.id))
    assert [r["entity_value"] for r in c2_rows_after] == ["FinalEntity"]


@pytest.mark.asyncio
async def test_entity_write_storage_error_claims_rollback_only_when_standalone(
    bm25_only_components, tmp_path: Path
):
    comp, _ = bm25_only_components
    storage = comp.storage
    c1 = _make_chunk("Chunk 1", source=tmp_path / "err1.md")
    await storage.upsert_chunks([c1])

    # Standalone failure: _rolls_back_if_standalone rolled back, message says so.
    with pytest.raises(StorageError, match="transaction rolled back") as standalone_exc:
        await storage.replace_entities_batch(
            [(str(c1.id), [{"entity_type": "person", "entity_value": object()}])]
        )
    assert "replace_entities_batch failed, transaction rolled back:" in str(standalone_exc.value)

    # Caller-owned transaction: _rolls_back_if_standalone defers rollback to caller,
    # so the StorageError must not claim the transaction was rolled back by this call.
    with pytest.raises(StorageError) as txn_exc:
        async with storage.transaction():
            await storage.replace_entities_batch(
                [(str(c1.id), [{"entity_type": "person", "entity_value": "Alice"}])]
            )
            await storage.replace_entities_batch(
                [(str(c1.id), [{"entity_type": "person", "entity_value": object()}])]
            )
    assert "replace_entities_batch failed:" in str(txn_exc.value)
    assert "rolled back" not in str(txn_exc.value)
    # Outer transaction() still rolled back the earlier write.
    assert await storage.get_entities_for_chunk(str(c1.id)) == []


@pytest.mark.asyncio
async def test_hold_orphans_batches_into_single_commit(bm25_only_components, tmp_path: Path):
    comp, _ = bm25_only_components
    storage = comp.storage

    retained_dir = (Path(comp.config.indexing.memory_dirs[0]) / "retained").resolve()
    retained_dir.mkdir(parents=True, exist_ok=True)
    comp.config.indexing.retain_missing_dirs = [str(retained_dir)]

    missing_files = [tmp_path / f"missing_{i}.md" for i in range(4)]
    unavailable_files = [tmp_path / f"unavail_{i}.md" for i in range(2)]
    retained_files = [retained_dir / f"kept_{i}.md" for i in range(2)]

    for p in missing_files + unavailable_files + retained_files:
        await storage.upsert_chunks([_make_chunk(f"content {p.name}", source=p)])
    for rp in retained_files:
        await storage.hold_source(rp, "scan_missing", as_stored=True)

    scan = OrphanScanResult(
        total_sources=len(missing_files) + len(unavailable_files) + len(retained_files),
        first_pass_orphans=len(missing_files) + len(retained_files),
        confirmed_orphans=missing_files + retained_files,
        unavailable_sources=unavailable_files,
    )

    commits, db = _trace_commits(storage)
    try:
        outcome = await hold_orphans(storage, scan, comp.config.indexing)
    finally:
        db.set_trace_callback(None)

    assert outcome.changed is True
    assert outcome.missing_held == 4
    assert outcome.unavailable_held == 2
    assert outcome.archived == 2
    assert len(commits) == 1

    held = {str(p) for p in await storage.get_held_sources()}
    for p in missing_files + unavailable_files:
        assert str(p) in held
    for rp in retained_files:
        assert str(rp) not in held


@pytest.mark.asyncio
async def test_import_chunks_preserve_ids_prefetches_in_batch(
    bm25_only_components, tmp_path: Path, monkeypatch
):
    comp, _ = bm25_only_components
    storage = comp.storage

    colliding_id = uuid4()
    existing = _make_chunk(
        "Existing different body at colliding id",
        source=tmp_path / "existing.md",
        chunk_id=colliding_id,
    )
    await storage.upsert_chunks([existing])

    embedder = AsyncMock()
    embedder.embed_texts = AsyncMock(side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts])
    embedder.dimension = 1024

    preserved_ids = [uuid4() for _ in range(9)]
    bundle_ids = [colliding_id, *preserved_ids]
    bundle = {
        "version": BUNDLE_VERSION,
        "format": BUNDLE_FORMAT,
        "chunks": [
            _chunk_to_dict(
                _make_chunk(
                    f"Imported body #{idx}",
                    source=(tmp_path / f"imp_{idx}.md").resolve(),
                    chunk_id=bid,
                )
            )
            for idx, bid in enumerate(bundle_ids)
        ],
    }
    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")

    batch_calls: list[list[UUID]] = []
    orig_batch = storage.get_chunks_batch

    async def _spy_batch(chunk_ids, **kwargs):
        batch_calls.append(list(chunk_ids))
        return await orig_batch(chunk_ids, **kwargs)

    monkeypatch.setattr(storage, "get_chunks_batch", _spy_batch)

    stats = await import_chunks(
        storage,
        embedder,
        bundle_path,
        preserve_ids=True,
        extract_entities=False,
    )

    assert stats.imported_chunks == 10
    # Must NOT call get_chunks_batch per-record inside the loop.
    single_id_calls = [call for call in batch_calls if len(call) == 1]
    assert single_id_calls == []
    assert any(len(call) == 10 for call in batch_calls)

    # Unused IDs were preserved; colliding ID got a fresh UUID.
    preserved_rows = await orig_batch(preserved_ids)
    assert set(preserved_rows) == set(preserved_ids)
    colliding_row = (await orig_batch([colliding_id]))[colliding_id]
    assert colliding_row.content == "Existing different body at colliding id"


class _NonReentrantBackend:
    """A backend with the entity and hold methods, no batch method, no ``_in_transaction``,
    and a ``transaction()`` that refuses to nest."""

    def __init__(self) -> None:
        self.entries = 0
        self.open = False
        self.calls: list[tuple[str, str]] = []

    @contextlib.asynccontextmanager
    async def transaction(self, *, wait: float = 0.0):
        if self.open:
            raise RuntimeError("transaction() does not nest")
        self.entries += 1
        self.open = True
        try:
            yield
        finally:
            self.open = False

    async def filter_persisted_chunk_ids(self, ids):
        return set(ids)

    async def upsert_entities(self, chunk_id, rows):
        self.calls.append(("upsert", chunk_id))
        return len(rows)

    async def delete_entities_for_chunk(self, chunk_id):
        self.calls.append(("delete", chunk_id))

    async def hold_source(self, source, reason, *, as_stored=False):
        self.calls.append((reason, str(source)))
        return True

    async def release_absence_hold(self, source):
        self.calls.append(("release", str(source)))
        return True


@pytest.mark.asyncio
async def test_entity_fallback_composes_with_a_caller_transaction_it_cannot_see(tmp_path: Path):
    backend = _NonReentrantBackend()
    named = _make_chunk("Meeting with Alice Johnson on 2026-01-05", source=tmp_path / "a.md")
    plain = _make_chunk("nothing to extract here", source=tmp_path / "b.md")

    async with backend.transaction():
        written = await sync_entities_for_chunks(backend, [named, plain])

    assert backend.entries == 1
    assert written == 2
    assert backend.calls == [("upsert", str(named.id)), ("delete", str(plain.id))]


@pytest.mark.asyncio
async def test_hold_orphans_composes_with_a_caller_transaction_it_cannot_see(tmp_path: Path):
    backend = _NonReentrantBackend()
    gone, unreachable = tmp_path / "gone.md", tmp_path / "unreachable.md"
    result = OrphanScanResult(
        total_sources=2,
        first_pass_orphans=1,
        confirmed_orphans=[gone],
        unavailable_sources=[unreachable],
    )

    async with backend.transaction():
        outcome = await hold_orphans(backend, result, SimpleNamespace(retain_missing_dirs=False))

    assert backend.entries == 1
    assert outcome.changed
    assert backend.calls == [("scan_missing", str(gone)), ("scan_unavailable", str(unreachable))]


@pytest.mark.asyncio
async def test_hold_orphans_writes_each_hold_on_a_backend_that_cannot_say(tmp_path: Path):
    backend = _NonReentrantBackend()
    gone = tmp_path / "gone.md"
    result = OrphanScanResult(total_sources=1, first_pass_orphans=1, confirmed_orphans=[gone])

    outcome = await hold_orphans(backend, result, SimpleNamespace(retain_missing_dirs=False))

    assert backend.entries == 0
    assert outcome.changed
    assert backend.calls == [("scan_missing", str(gone))]
