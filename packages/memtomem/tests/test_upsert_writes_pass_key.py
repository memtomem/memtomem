"""An index pass's chunks are stored under the key the pass captured (#3305).

``IndexEngine._index_file`` takes one resolution of the path it read and keys
the pass by it (#3290). ``SqliteBackend.upsert_chunks`` resolved each chunk's
``source_file`` again when it wrote, so a leaf replaced by a symlink for the
length of that call and put back had its chunks filed under the link target's
key. Both ``_require_same_source`` checks around the write see the file's own
path, the first before the swap and the second after the restore, and pass.

The engine now hands the store its key, and the store writes it as given.

The swap is placed with a wrapper around the store's ``upsert_chunks``, so the
timing is deterministic; none of this is a live race.
"""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

import pytest

import memtomem.storage.sqlite_backend as backend_mod
from memtomem import privacy
from memtomem.config import StorageConfig
from memtomem.models import Chunk, ChunkMetadata
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import fts_source_text, norm_path

# Hits only the label rule a ``documents-patterns`` declaration covers, so in
# user scope the file is ``exempted`` and stored verbatim.
_LABEL = "password: hunter2"
_EXEMPT_DOC = (
    f"---\nredaction: documents-patterns\n---\n\n## Patterns\n\nCharlieword notes\n\n{_LABEL}\n"
)
_CLEAN = "## B\n\nBravoword entry about reviews\n"


@pytest.fixture(autouse=True)
def _reset_counters():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


def _rows(comp, path: Path) -> list[tuple[str, str, str, str]]:
    """``(id, content, scope, chunks_fts.source_file)`` of the rows stored under ``path``'s key."""
    rows = comp.storage._get_db().execute(
        "SELECT c.id, c.content, c.scope, f.source_file FROM chunks c "
        "LEFT JOIN chunks_fts f ON f.rowid = c.rowid WHERE c.source_file=? ORDER BY c.id",
        (norm_path(path),),
    )
    return [tuple(row) for row in rows.fetchall()]


def _project_shared_target(comp, tmp_path: Path) -> Path:
    """A registered ``project_shared`` file, indexed, for the swap to point at."""
    pdir = tmp_path / "proj" / ".memtomem" / "memories"
    pdir.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [pdir]
    target = pdir / "target.md"
    target.write_text(_CLEAN, encoding="utf-8")
    return target


def _swap_during_upsert(monkeypatch, storage, leaf: Path, target: Path, aside: Path) -> list:
    """Make ``leaf`` a link to ``target`` for the first ``upsert_chunks`` call only.

    The file is moved to ``aside`` and put back when the call returns, so every
    later look at the path finds the original. Returns the list of swaps made,
    for the test to assert the call was reached.
    """
    real = storage.upsert_chunks
    swaps: list[str] = []

    async def wrapper(*args, **kwargs):
        if swaps:
            return await real(*args, **kwargs)
        swaps.append("upsert_chunks")
        leaf.rename(aside)
        leaf.symlink_to(target)
        try:
            return await real(*args, **kwargs)
        finally:
            leaf.unlink()
            aside.rename(leaf)

    monkeypatch.setattr(storage, "upsert_chunks", wrapper)
    return swaps


@pytest.mark.requires_symlinks
async def test_a_leaf_swapped_during_the_upsert_is_stored_under_its_own_key(
    bm25_only_components, tmp_path, monkeypatch
):
    """The issue's case: a user-scope file's exempted text, swapped toward a shared file."""
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    target = _project_shared_target(comp, tmp_path)
    assert (await engine.index_file(target)).indexed_chunks == 1
    target_rows = _rows(comp, target)
    assert [row[2] for row in target_rows] == ["project_shared"]
    declared = mem_dir / "declared.md"
    declared.write_text(_EXEMPT_DOC, encoding="utf-8")
    swaps = _swap_during_upsert(
        monkeypatch, engine._storage, declared, target, tmp_path / "aside.md"
    )

    stats = await engine.index_file(declared)

    assert swaps == ["upsert_chunks"], "the store's write was never reached"
    assert stats.indexed_chunks == 1, stats
    assert stats.exempted_files == 1, "the declared exemption must apply for the test to mean it"
    # Before #3305 this row was stored under ``target.md``'s key: the store
    # resolved the chunk's path again, through the link.
    rows = _rows(comp, declared)
    assert len(rows) == 1
    _, content, scope, fts_source = rows[0]
    assert scope == "user"
    assert _LABEL in content
    assert fts_source == fts_source_text(norm_path(declared))
    assert _rows(comp, target) == target_rows
    assert not declared.is_symlink() and declared.read_text(encoding="utf-8") == _EXEMPT_DOC


@pytest.mark.requires_symlinks
async def test_a_forced_reindex_swapped_during_the_upsert_updates_the_row_in_place(
    bm25_only_components, tmp_path, monkeypatch
):
    """``force`` re-upserts the reused ids, so the store takes its UPDATE branch."""
    comp, mem_dir = bm25_only_components
    engine = comp.index_engine
    target = _project_shared_target(comp, tmp_path)
    assert (await engine.index_file(target)).indexed_chunks == 1
    target_rows = _rows(comp, target)
    declared = mem_dir / "declared.md"
    declared.write_text(_EXEMPT_DOC, encoding="utf-8")
    assert (await engine.index_file(declared)).indexed_chunks == 1
    first = _rows(comp, declared)
    assert len(first) == 1
    swaps = _swap_during_upsert(
        monkeypatch, engine._storage, declared, target, tmp_path / "aside.md"
    )

    stats = await engine.index_file(declared, force=True)

    assert swaps == ["upsert_chunks"], "the store's write was never reached"
    assert stats.indexed_chunks == 1, stats
    # Before #3305 the UPDATE moved this row to ``target.md``'s key.
    assert _rows(comp, declared) == first
    assert _rows(comp, target) == target_rows
    assert not declared.is_symlink() and declared.read_text(encoding="utf-8") == _EXEMPT_DOC


@pytest.fixture
async def store(tmp_path):
    backend = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "upsert.db"), dimension=2)
    await backend.initialize()
    try:
        yield backend
    finally:
        await backend.close()


def _chunk(source: Path, content: str = "body text") -> Chunk:
    return Chunk(content=content, metadata=ChunkMetadata(source_file=source), embedding=[0.1, 0.2])


def _stored(store: SqliteBackend) -> list[tuple[str, str]]:
    """``(chunks.source_file, chunks_fts.source_file)`` of every row, joined by rowid."""
    return (
        store._get_db()
        .execute(
            "SELECT c.source_file, f.source_file FROM chunks c "
            "LEFT JOIN chunks_fts f ON f.rowid = c.rowid ORDER BY c.rowid"
        )
        .fetchall()
    )


def _linked_pair(tmp_path: Path) -> tuple[Path, Path]:
    """``link.md``, a symlink to ``real.md``."""
    real = tmp_path / "real.md"
    real.write_text("real\n", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(real)
    return link, real


@pytest.mark.requires_symlinks
async def test_a_given_source_key_is_stored_as_given_without_resolving(
    store, tmp_path, monkeypatch
):
    link, _ = _linked_pair(tmp_path)
    key = str(tmp_path / "as-captured.md")

    def no_resolution(path):
        raise AssertionError(f"resolved {path} although a key was given")

    monkeypatch.setattr(backend_mod, "norm_path", no_resolution)
    chunk = _chunk(link)

    assert await store.upsert_chunks([chunk], source_key=key) == 1
    assert _stored(store) == [(key, "as-captured")]

    # The UPDATE branch (same id again) rewrites both source columns from the
    # key it is given, so a second key with another name shows each was written.
    moved = str(tmp_path / "moved-key.md")
    chunk.content = "changed body"
    assert await store.upsert_chunks([chunk], source_key=moved) == 1
    assert store._get_db().execute("SELECT id FROM chunks").fetchall() == [(str(chunk.id),)]
    assert _stored(store) == [(moved, "moved-key")]


@pytest.mark.requires_symlinks
async def test_without_a_source_key_the_store_still_resolves(store, tmp_path):
    """The default the other callers rely on."""
    link, real = _linked_pair(tmp_path)

    assert await store.upsert_chunks([_chunk(link)]) == 1
    assert _stored(store) == [(norm_path(real), "real")]


# The second pair differs only in case: two files in a case-sensitive directory,
# but equal as Windows paths, so the guard must compare strings. Pure Windows
# paths make that pair on every platform; the guard refuses before any path is
# touched.
@pytest.mark.parametrize(
    ("first", "second"),
    [
        (Path("a.md"), Path("b.md")),
        (PureWindowsPath("C:/mem/Note.md"), PureWindowsPath("C:/mem/note.md")),
    ],
)
async def test_a_source_key_for_chunks_of_two_files_is_refused_before_the_store_is_opened(
    store, monkeypatch, first, second
):
    def no_connection():
        raise AssertionError("the store was opened for a batch it must refuse")

    monkeypatch.setattr(store, "_get_db", no_connection)
    chunks = [_chunk(first), _chunk(second, "other body")]

    with pytest.raises(ValueError, match="source_key"):
        await store.upsert_chunks(chunks, source_key=str(first))
