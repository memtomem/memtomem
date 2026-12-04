"""The chunker's read-only answer comes from the pass's one resolution of the path (#3306).

``IndexEngine.chunk_content`` stamps ``source_read_only`` on every chunk of a
file under a configured read-only root. It asked ``is_read_only_source`` with
the path it was handed, which resolves that path again. ``_index_file`` had
already taken one resolution (the one its key, scope and masking entry come
from, #3290), so a path changed for the length of the chunker call and then put
back had a file under a read-only root stored with ``source_read_only = 0`` and
a ``source_span_hash``: the shape of an editable chunk.

The chunker now matches that resolution as given, and keeps the old lookup
beside it so the answer is never less protective than it was for the same
filesystem state.

Both swap tests place the swap with a wrapper around the call they target. That makes
the timing deterministic; none of this is a live race. Every test that indexes
does so once in its own store and checks that a chunk was indexed, so a receipt
hit cannot answer for the chunker.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from memtomem.storage.sqlite_helpers import is_under_any_root, norm_path, resolve_path

_TEXT = "## A\n\nAlphaword body text about the vault.\n"
_OUTSIDE_TEXT = "## B\n\nBravoword body text outside every root.\n"


def _stored(comp, key: Path) -> list[tuple[int, str | None]]:
    rows = comp.storage._get_db().execute(
        "SELECT source_read_only, source_span_hash FROM chunks WHERE source_file=? ORDER BY id",
        (norm_path(key),),
    )
    return [(row[0], row[1]) for row in rows.fetchall()]


def _protect(comp, tmp_path: Path) -> Path:
    protected = tmp_path / "protected"
    protected.mkdir()
    comp.config.indexing.read_only_memory_dirs = [protected]
    return protected


def _outside(tmp_path: Path) -> Path:
    outside = tmp_path / "outside"
    outside.mkdir()
    plain = outside / "plain.md"
    plain.write_text(_OUTSIDE_TEXT, encoding="utf-8")
    return plain


def _swap_during_chunking(monkeypatch, engine, entry: Path, target: Path, aside: Path) -> list:
    """Make ``entry`` a link to ``target`` for the first ``chunk_content`` call only.

    ``entry`` (a file or a directory) is moved to ``aside`` and put back when the
    call returns, so every later look at the path finds the original. Returns the
    list of swaps made, for the test to assert the call was reached.
    """
    real = engine.chunk_content
    swaps: list[str] = []

    def wrapper(*args, **kwargs):
        if swaps:
            return real(*args, **kwargs)
        swaps.append("chunk_content")
        entry.rename(aside)
        try:
            entry.symlink_to(target, target_is_directory=target.is_dir())
            return real(*args, **kwargs)
        finally:
            # On Windows CPython removes a directory link with RemoveDirectoryW.
            if entry.is_symlink():
                entry.unlink()
            aside.rename(entry)

    monkeypatch.setattr(engine, "chunk_content", wrapper)
    return swaps


@pytest.mark.requires_symlinks
async def test_a_leaf_swapped_while_chunking_keeps_its_targets_read_only_flag(
    bm25_only_components, tmp_path, monkeypatch
):
    """The issue's case: the non-stream bulk path hands the chunker the leaf as found."""
    comp, mem_dir = bm25_only_components
    protected = _protect(comp, tmp_path)
    source = protected / "source.md"
    source.write_text(_TEXT, encoding="utf-8")
    leaf = mem_dir / "readonly.md"
    leaf.symlink_to(source)
    swaps = _swap_during_chunking(
        monkeypatch, comp.index_engine, leaf, _outside(tmp_path), tmp_path / "aside.md"
    )

    stats = await comp.index_engine.index_path(mem_dir)

    assert swaps == ["chunk_content"], "the chunker was never reached"
    assert stats.indexed_chunks == 1, stats
    # Before #3306 this row was ``(0, <hash>)``: the chunker resolved the leaf
    # again, through the link to a file under no read-only root.
    assert _stored(comp, source) == [(1, None)]
    assert leaf.is_symlink() and leaf.resolve() == source.resolve()
    assert comp.index_engine.is_read_only_source(source)


@pytest.mark.requires_symlinks
async def test_a_directory_swapped_while_chunking_keeps_the_files_read_only_flag(
    bm25_only_components, tmp_path, monkeypatch
):
    """A directory inside the resolution, replaced for the chunker call, is not followed."""
    comp, _ = bm25_only_components
    protected = _protect(comp, tmp_path)
    sub = protected / "sub"
    sub.mkdir()
    source = sub / "source.md"
    source.write_text(_TEXT, encoding="utf-8")
    elsewhere = _outside(tmp_path).parent
    (elsewhere / "source.md").write_text(_TEXT, encoding="utf-8")
    swaps = _swap_during_chunking(
        monkeypatch, comp.index_engine, sub, elsewhere, tmp_path / "aside"
    )

    # ``lock_held``: otherwise the pass holds the sidecar ``sub/.source.md.lock``
    # open while it chunks, and Windows refuses to rename a directory with an
    # open file in it. The pass is the same either way.
    stats = await comp.index_engine.index_file(source, lock_held=True)

    assert swaps == ["chunk_content"], "the chunker was never reached"
    assert stats.indexed_chunks == 1, stats
    # Before #3306 the chunker resolved the path through the replaced
    # directory, to a file under no read-only root, and stored ``(0, <hash>)``.
    assert _stored(comp, source) == [(1, None)]
    assert not sub.is_symlink() and source.read_text(encoding="utf-8") == _TEXT


@pytest.mark.requires_symlinks
async def test_a_link_inside_a_read_only_root_that_points_out_stays_read_only(
    bm25_only_components, tmp_path
):
    """The lookup on the path as handed over is kept: it alone sees where the entry lives.

    A link inside the root pointing out of it resolves to a file under no
    read-only root, so the pass's resolution says editable. The directory entry
    is still inside the root, and the store held such a chunk read-only before
    #3306 too.
    """
    comp, _ = bm25_only_components
    protected = _protect(comp, tmp_path)
    plain = _outside(tmp_path)
    alias = protected / "out.md"
    alias.symlink_to(plain)

    stats = await comp.index_engine.index_path(protected)

    assert stats.indexed_chunks == 1, stats
    assert _stored(comp, plain) == [(1, None)]
    # The doctor and the budget audit answer as the indexer does for the
    # spelling they are handed. The audit hands over the stored key, which
    # names the target and has lost the entry, so it sees an editable chunk
    # here; that was so before #3306 as well.
    engine = comp.index_engine
    assert [c.metadata.source_read_only for c in engine.chunk_content(alias, _OUTSIDE_TEXT)] == [
        True
    ]
    assert [c.metadata.source_read_only for c in engine.chunk_content(plain, _OUTSIDE_TEXT)] == [
        False
    ]


@pytest.mark.parametrize(
    "case",
    [
        "under_root",
        pytest.param("link_into_root", marks=pytest.mark.requires_symlinks),
        "outside_every_root",
    ],
)
async def test_the_doctors_call_answers_as_the_indexer_stored(bm25_only_components, tmp_path, case):
    """``chunk_content`` with no resolution passed gives the stored flags for the same path."""
    comp, mem_dir = bm25_only_components
    protected = _protect(comp, tmp_path)
    if case == "under_root":
        path = key = protected / "note.md"
        key.write_text(_TEXT, encoding="utf-8")
        walk = protected
    elif case == "link_into_root":
        key = protected / "note.md"
        key.write_text(_TEXT, encoding="utf-8")
        path = mem_dir / "alias.md"
        path.symlink_to(key)
        walk = mem_dir
    else:
        path = key = mem_dir / "note.md"
        key.write_text(_TEXT, encoding="utf-8")
        walk = mem_dir

    stats = await comp.index_engine.index_path(walk)

    assert stats.indexed_chunks == 1, stats
    chunks = comp.index_engine.chunk_content(path, _TEXT)
    assert [
        (int(c.metadata.source_read_only), c.metadata.source_span_hash) for c in chunks
    ] == _stored(comp, key)
    assert _stored(comp, key)[0][0] == (case != "outside_every_root")


def test_a_resolved_spelling_is_matched_as_given(tmp_path):
    protected = tmp_path / "protected"
    protected.mkdir()
    inside = protected / "x.md"
    inside.write_text(_TEXT, encoding="utf-8")
    roots = [protected]

    assert is_under_any_root(resolve_path(inside), roots, resolved=True)
    assert is_under_any_root(resolve_path(protected), roots, resolved=True)
    assert not is_under_any_root(resolve_path(_outside(tmp_path)), roots, resolved=True)


@pytest.mark.requires_symlinks
def test_a_resolved_spelling_is_not_resolved_again(tmp_path):
    """A link given as resolved is matched by its own spelling, not its target's.

    The link sits two levels below a directory that is not the root, so the
    root-depth identity check looks at that directory and cannot decide it.
    """
    protected = tmp_path / "protected"
    protected.mkdir()
    inside = protected / "x.md"
    inside.write_text(_TEXT, encoding="utf-8")
    deep = tmp_path / "elsewhere" / "deep"
    deep.mkdir(parents=True)
    link = resolve_path(deep) / "link.md"
    link.symlink_to(inside)

    assert not is_under_any_root(link, [protected], resolved=True)
    assert is_under_any_root(link, [protected])
