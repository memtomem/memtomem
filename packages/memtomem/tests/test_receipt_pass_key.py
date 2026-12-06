"""The index receipt is read and written under the pass's key, never a fresh resolution (#3991).

``_index_file`` takes the source's key once, with the content it read. The
receipt helpers used to resolve the path again themselves: ``record`` for the
state digest and the row key, ``reusable`` for the lookup and the digest. A
leaf replaced by a symlink for the length of either call, and put back, then
read or wrote another source's receipt, and the checks around the call saw
the restored leaf.

Each test wraps one helper (the engine imports both at call time) so that the
first call runs with ``declared.md`` renamed aside and a link to ``target.md``
in its place, then puts the file back. This places the swap deterministically;
it is not a live race.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from memtomem.indexing import source_receipt
from memtomem.indexing.source_receipt import content_hash, receipt_as_stored, state_as_stored
from memtomem.storage.sqlite_helpers import norm_path

pytestmark = pytest.mark.anyio

# The controls use regular files only; only the swap needs a symlink.
_SWAP = pytest.mark.parametrize(
    "swap",
    [False, pytest.param(True, marks=pytest.mark.requires_symlinks)],
    ids=["control", "swap"],
)

_T = "# Target\n\nterrapin harbour notes\n"
_D = "# Declared\n\ndrumlin quarry notes\n"
_X = "# Declared\n\nearlier xylophone notes\n"


def _swap_once(monkeypatch, name: str, declared: Path, target: Path) -> list[bool]:
    """Run the first call of ``source_receipt.<name>`` with ``declared`` linked to ``target``."""
    real = getattr(source_receipt, name)
    swapped: list[bool] = []

    def wrapper(*args, **kwargs):
        if swapped:
            return real(*args, **kwargs)
        aside = declared.with_name(declared.name + ".aside")
        declared.rename(aside)
        try:
            declared.symlink_to(target)
            try:
                return real(*args, **kwargs)
            finally:
                declared.unlink()
        finally:
            aside.rename(declared)
            swapped.append(True)

    monkeypatch.setattr(source_receipt, name, wrapper)
    return swapped


def _contents(comp, key: str) -> list[str]:
    rows = (
        comp.storage._get_db()
        .execute("SELECT content FROM chunks WHERE source_file=? ORDER BY id", (key,))
        .fetchall()
    )
    return [row[0] for row in rows]


async def _index(comp, path: Path):
    stats = await comp.index_engine.index_file(path)
    assert not stats.errors, stats.errors
    return stats


@_SWAP
async def test_record_files_the_receipt_under_the_pass_key(bm25_only_components, monkeypatch, swap):
    comp, directory = bm25_only_components
    target, declared = directory / "target.md", directory / "declared.md"
    target.write_text(_T, encoding="utf-8")
    await _index(comp, target)
    target_key, declared_key = norm_path(target), norm_path(declared)

    declared.write_text(_D, encoding="utf-8")
    if swap:
        swapped = _swap_once(monkeypatch, "record", declared, target)
    stats = await _index(comp, declared)
    assert stats.indexed_chunks > 0
    if swap:
        assert swapped == [True], "record was never called"
    assert declared.is_file() and not declared.is_symlink()

    db = comp.storage._get_db()
    dimension = comp.index_engine._embedder.dimension
    target_receipt = receipt_as_stored(db, target_key)
    assert target_receipt is not None and target_receipt[0] == content_hash(_T)
    declared_receipt = receipt_as_stored(db, declared_key)
    assert declared_receipt is not None
    assert declared_receipt[0] == content_hash(_D)
    declared_state = state_as_stored(db, declared_key, dimension)
    assert declared_state is not None and declared_receipt[1] == declared_state[0]

    # The target later holds the declared file's bytes: its stale rows must not
    # be certified by a receipt that names those bytes.
    target.write_text(_D, encoding="utf-8")
    stats = await _index(comp, target)
    assert stats.indexed_chunks > 0
    assert any("drumlin" in c for c in _contents(comp, target_key))
    assert not any("terrapin" in c for c in _contents(comp, target_key))


@_SWAP
async def test_reusable_does_not_take_another_source_receipt(
    bm25_only_components, monkeypatch, swap
):
    comp, directory = bm25_only_components
    target, declared = directory / "target.md", directory / "declared.md"
    declared.write_text(_X, encoding="utf-8")
    await _index(comp, declared)
    declared.write_text(_D, encoding="utf-8")
    target.write_text(_D, encoding="utf-8")
    await _index(comp, target)
    declared_key = norm_path(declared)

    if swap:
        swapped = _swap_once(monkeypatch, "reusable", declared, target)
    await _index(comp, declared)
    if swap:
        assert swapped == [True], "reusable was never called"
    assert declared.is_file() and not declared.is_symlink()

    contents = _contents(comp, declared_key)
    assert any("drumlin" in c for c in contents)
    assert not any("xylophone" in c for c in contents)


@_SWAP
async def test_reusable_honours_the_pass_key_own_receipt(bm25_only_components, monkeypatch, swap):
    """A valid receipt is still taken, from the declared file's own key and rows."""
    comp, directory = bm25_only_components
    target, declared = directory / "target.md", directory / "declared.md"
    target.write_text(_T, encoding="utf-8")
    declared.write_text(_D, encoding="utf-8")
    await _index(comp, target)
    await _index(comp, declared)

    chunker = Mock(wraps=comp.index_engine.chunk_content)
    monkeypatch.setattr(comp.index_engine, "chunk_content", chunker)
    if swap:
        swapped = _swap_once(monkeypatch, "reusable", declared, target)
    await _index(comp, declared)
    if swap:
        assert swapped == [True], "reusable was never called"
    assert declared.is_file() and not declared.is_symlink()
    chunker.assert_not_called()
