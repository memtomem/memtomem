"""A source stored only under a key from before Unicode folding is moved to the folded key (#2926).

On macOS keys are folded to NFC, so a re-index looks a file up by the folded
key. Rows a store wrote before folding sit under the unfolded spelling, which
that lookup does not find: a changed file was written again under the folded
key while the old rows stayed searchable, and a hold under the old spelling
was never released (#2907). Opening the store now moves such a source to the
folded key when nothing else answers to that key. A source already split
across both spellings is left as it is.

Each reopen test indexes through the real stack, rewrites the source to a legacy
spelling the way a store from before folding holds it, closes the store and
opens it again. Folding is forced on, so the tests run on every platform.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from helpers import filesystem_keeps_unicode_forms_apart, isolate_memtomem_env
from memtomem.config import Mem2MemConfig
from memtomem.errors import StorageStartupError
from memtomem.models import CONSOLIDATED_SUFFIX, ORIGIN_CONSOLIDATION_POLICY
from memtomem.server.component_factory import Components, close_components, create_components
from memtomem.storage import sqlite_helpers
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD, RELINKED_HOLD
from memtomem.storage.sqlite_helpers import fts_source_text, norm_path, utc_stamp

SCAN_MISSING_HOLD = "scan_missing"


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mem2MemConfig:
    isolate_memtomem_env(monkeypatch)
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir(exist_ok=True)
    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = tmp_path / "legacy.db"
    cfg.indexing.memory_dirs = [mem_dir]
    cfg.embedding.dimension = 1024
    cfg.search.enable_dense = False
    return cfg


async def _open(config: Mem2MemConfig) -> Components:
    return await create_components(config, load_ambient_config=False)


def _db(comp: Components) -> sqlite3.Connection:
    return comp.storage._get_db()


def _note(config: Mem2MemConfig, name: str, body: str, *, folder: str = "work") -> Path:
    folder = unicodedata.normalize("NFC", folder)
    path = config.indexing.memory_dirs[0] / folder / unicodedata.normalize("NFC", name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## Note\n\n{body} lives here\n", encoding="utf-8")
    return path


async def _indexed(comp: Components, path: Path) -> str:
    stats = await comp.index_engine.index_file(path)
    assert stats.indexed_chunks == 1, stats
    return norm_path(path)


def _nfd(key: str) -> str:
    legacy = unicodedata.normalize("NFD", key)
    assert legacy != key
    return legacy


def _move_key(comp: Components, old: str, new: str, *, origin: str | None = None) -> None:
    """Rewrite every row the store keys by ``old`` to ``new``, as a store from before folding."""
    db = _db(comp)
    rowids = [r[0] for r in db.execute("SELECT rowid FROM chunks WHERE source_file=?", (old,))]
    db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (new, old))
    if origin is not None:
        db.execute("UPDATE chunks SET origin=? WHERE source_file=?", (origin, new))
    for rowid in rowids:
        db.execute(
            "UPDATE chunks_fts SET source_file=? WHERE rowid=?", (fts_source_text(new), rowid)
        )
    for table in ("source_index_receipts", "held_sources", "pending_source_checks"):
        db.execute(f"UPDATE {table} SET source_file=? WHERE source_file=?", (new, old))  # nosec B608
    for prefix in ("ai_summary:", "chunk_descriptions:ai_summary:"):
        db.execute("UPDATE _memtomem_meta SET key=? WHERE key=?", (prefix + new, prefix + old))
    db.commit()


def _hold(comp: Components, key: str, reason: str) -> None:
    db = _db(comp)
    now = utc_stamp(datetime.now(timezone.utc))
    db.execute(
        "INSERT INTO held_sources(source_file, first_seen_at, last_checked_at, reason) "
        "VALUES (?, ?, ?, ?)",
        (key, now, now, reason),
    )
    db.commit()


def _release(comp: Components, key: str) -> None:
    """Lift the hold on ``key`` wherever the open left it: under that spelling or the folded one."""
    db = _db(comp)
    for spelling in {key, sqlite_helpers.fold_path_form(key)}:
        db.execute("DELETE FROM held_sources WHERE source_file=?", (spelling,))
    db.commit()


async def _stays_withheld(comp: Components, word: str, chunk_id: str) -> bool:
    """Neither ranked search nor a read by id returns the row."""
    return (not await _found(comp, word)) and (
        await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    )


def _chunk_id(comp: Components, key: str) -> str:
    return _db(comp).execute("SELECT id FROM chunks WHERE source_file=?", (key,)).fetchone()[0]


def _reason(comp: Components, key: str) -> str | None:
    row = (
        _db(comp).execute("SELECT reason FROM held_sources WHERE source_file=?", (key,)).fetchone()
    )
    return row[0] if row else None


def _keys(comp: Components, *keys: str) -> set[str]:
    marks = ",".join("?" for _ in keys)
    return {
        r[0]
        for r in _db(comp).execute(
            f"SELECT DISTINCT source_file FROM chunks WHERE source_file IN ({marks})",  # nosec B608
            keys,
        )
    }


async def _found(comp: Components, word: str) -> bool:
    comp.search_pipeline.invalidate_cache()
    return bool((await comp.search_pipeline.search(word))[0])


@pytest.mark.asyncio
async def test_a_changed_file_is_written_once_after_its_legacy_key_moves(config) -> None:
    # The issue's measurement: the old content must not stay searchable once
    # the file changed and was indexed again.
    comp = await _open(config)
    path = _note(config, "café.md", "oldheron")
    key = await _indexed(comp, path)
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {key}
        path.write_text("## Note\n\nnewheron lives here\n", encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert _keys(comp, key, legacy) == {key}
        assert await _found(comp, "newheron")
        assert not await _found(comp, "oldheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [RELINKED_HOLD, SCAN_MISSING_HOLD])
async def test_a_hold_on_a_legacy_key_moves_with_it_and_a_clean_index_lifts_it(
    config, reason: str
) -> None:
    # #2907: a hold under the unfolded key was never released, because a
    # clean index releases under the folded key.
    comp = await _open(config)
    path = _note(config, "café.md", "heldheron")
    key = await _indexed(comp, path)
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    _hold(comp, legacy, reason)
    assert _reason(comp, legacy) == reason
    assert not await _found(comp, "heldheron")
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _reason(comp, key) == reason
        assert _reason(comp, legacy) is None
        assert not await _found(comp, "heldheron")

        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert _reason(comp, key) is None
        assert _reason(comp, legacy) is None
        assert await _found(comp, "heldheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_moved_source_keeps_its_chunk_identity(config) -> None:
    comp = await _open(config)
    path = _note(config, "café.md", "keptheron")
    key = await _indexed(comp, path)
    db = _db(comp)
    db.execute(
        "UPDATE chunks SET namespace='custom', access_count=5, scope='project_local', "
        "project_root='/p' WHERE source_file=?",
        (key,),
    )
    db.commit()
    before = db.execute(
        "SELECT id, rowid, namespace, access_count, scope, project_root FROM chunks "
        "WHERE source_file=?",
        (key,),
    ).fetchall()
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    await close_components(comp)

    comp = await _open(config)
    try:
        db = _db(comp)
        after = db.execute(
            "SELECT id, rowid, namespace, access_count, scope, project_root FROM chunks "
            "WHERE source_file=?",
            (key,),
        ).fetchall()
        assert after == before
        fts = db.execute(
            "SELECT source_file FROM chunks_fts WHERE rowid=?", (before[0][1],)
        ).fetchone()
        assert fts == (fts_source_text(key),)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("mix", ["one_component", "inside_a_component"])
async def test_a_partly_unfolded_key_is_moved(config, mix: str) -> None:
    comp = await _open(config)
    # An accented directory too, so a legacy key that decomposes only the
    # file name differs from the fully decomposed one.
    path = _note(config, "éé.md", "mixedheron", folder="réunion")
    key = await _indexed(comp, path)
    parent, name = key.rsplit("/", 1) if "/" in key else key.rsplit("\\", 1)
    sep = key[len(parent)]
    if mix == "one_component":
        legacy = parent + sep + unicodedata.normalize("NFD", name)
    else:
        legacy = parent + sep + unicodedata.normalize("NFD", name[0]) + name[1:]
    assert legacy not in {key, unicodedata.normalize("NFD", key)}
    assert sqlite_helpers.fold_path_form(legacy) == key
    _move_key(comp, key, legacy)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {key}
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_source_split_across_both_spellings_is_left_alone(
    config, caplog: pytest.LogCaptureFixture
) -> None:
    comp = await _open(config)
    path = _note(config, "café.md", "currentheron")
    key = await _indexed(comp, path)
    stale = await _indexed(comp, _note(config, "stale.md", "staleheron"))
    legacy = _nfd(key)
    _move_key(comp, stale, legacy)
    await close_components(comp)

    with caplog.at_level(logging.WARNING):
        comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {key, legacy}
        warnings = [r.getMessage() for r in caplog.records if "legacy" in r.getMessage()]
        assert len(warnings) == 1, warnings
        assert key not in warnings[0] and legacy not in warnings[0]
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_two_legacy_spellings_with_rows_are_left_alone(config) -> None:
    comp = await _open(config)
    key = await _indexed(comp, _note(config, "éé.md", "firstheron"))
    other = await _indexed(comp, _note(config, "other.md", "secondheron"))
    full = _nfd(key)
    parent = key[: -len("éé.md")]
    partial = parent + unicodedata.normalize("NFD", "é") + "é.md"
    assert len({key, full, partial}) == 3
    _move_key(comp, key, full)
    _move_key(comp, other, partial)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, full, partial) == {full, partial}
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("table", ["held_sources", "pending_source_checks", "receipt", "cache"])
async def test_state_under_the_folded_key_keeps_the_legacy_key_where_it_is(
    config, table: str
) -> None:
    comp = await _open(config)
    path = _note(config, "café.md", "blockedheron")
    key = await _indexed(comp, path)
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    db = _db(comp)
    now = utc_stamp(datetime.now(timezone.utc))
    if table == "held_sources":
        _hold(comp, key, SCAN_MISSING_HOLD)
    elif table == "pending_source_checks":
        db.execute(
            "INSERT INTO pending_source_checks(source_file, queued_at) VALUES (?, ?)", (key, now)
        )
    elif table == "receipt":
        db.execute(
            "INSERT INTO source_index_receipts(source_file, source_hash, policy, state_hash) "
            "VALUES (?, 'h', 'p', 's')",
            (key,),
        )
    else:
        db.execute(
            "INSERT INTO _memtomem_meta(key, value) VALUES (?, 'kept summary')",
            ("ai_summary:" + key,),
        )
    db.commit()
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        if table == "cache":
            row = (
                _db(comp)
                .execute("SELECT value FROM _memtomem_meta WHERE key=?", ("ai_summary:" + key,))
                .fetchone()
            )
            assert row == ("kept summary",)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_legacy_cache_entry_moves_with_its_source(config) -> None:
    comp = await _open(config)
    path = _note(config, "café.md", "cachedheron")
    key = await _indexed(comp, path)
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    db = _db(comp)
    for prefix in ("ai_summary:", "chunk_descriptions:ai_summary:"):
        db.execute(
            "INSERT OR REPLACE INTO _memtomem_meta(key, value) VALUES (?, ?)",
            (prefix + legacy, prefix + "value"),
        )
    db.commit()
    await close_components(comp)

    comp = await _open(config)
    try:
        db = _db(comp)
        for prefix in ("ai_summary:", "chunk_descriptions:ai_summary:"):
            assert db.execute(
                "SELECT value FROM _memtomem_meta WHERE key=?", (prefix + key,)
            ).fetchone() == (prefix + "value",)
            assert (
                db.execute(
                    "SELECT 1 FROM _memtomem_meta WHERE key=?", (prefix + legacy,)
                ).fetchone()
                is None
            )
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_policy_summary_moves_with_its_held_parent(config) -> None:
    # The parent has no chunks, only a redaction hold, and the summary derived
    # from it is hidden through that hold. Moved together, the summary stays
    # hidden, in search and by id.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    summary = await _indexed(comp, _note(config, "summary.md", "summaryheron"))
    legacy = _nfd(key)
    _move_key(comp, summary, legacy + CONSOLIDATED_SUFFIX, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    chunk_id = (
        _db(comp)
        .execute("SELECT id FROM chunks WHERE source_file=?", (legacy + CONSOLIDATED_SUFFIX,))
        .fetchone()[0]
    )
    assert not await _found(comp, "summaryheron")
    assert await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key + CONSOLIDATED_SUFFIX, legacy + CONSOLIDATED_SUFFIX) == {
            key + CONSOLIDATED_SUFFIX
        }
        assert _reason(comp, key) == REDACTION_BLOCKED_HOLD
        assert not await _found(comp, "summaryheron")
        assert await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_summary_is_not_moved_under_a_parent_held_at_the_folded_key(config) -> None:
    # A rowless hold at the folded parent would hide the summary once it moved
    # there; the unit stays where it is and stays searchable.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    summary = await _indexed(comp, _note(config, "summary.md", "visibleheron"))
    legacy = _nfd(key)
    _move_key(comp, summary, legacy + CONSOLIDATED_SUFFIX, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, key, SCAN_MISSING_HOLD)
    assert await _found(comp, "visibleheron")
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key + CONSOLIDATED_SUFFIX, legacy + CONSOLIDATED_SUFFIX) == {
            legacy + CONSOLIDATED_SUFFIX
        }
        assert await _found(comp, "visibleheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_nothing_moves_when_keys_are_not_folded(config, monkeypatch) -> None:
    comp = await _open(config)
    key = await _indexed(comp, _note(config, "café.md", "plainheron"))
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    await close_components(comp)

    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", False)
    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_summary_chain_moves_only_with_its_root(config) -> None:
    # ``L + S`` is the summary of ``L`` and also the parent of ``L + S + S``.
    # The root's destination holds a receipt, so ``L`` cannot move; neither may
    # ``L + S``, or it would be judged by an unheld ``K`` and come into view.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    summary = await _indexed(comp, _note(config, "summary.md", "chainheron"))
    _move_key(comp, summary, legacy + CONSOLIDATED_SUFFIX, origin=ORIGIN_CONSOLIDATION_POLICY)
    deeper = await _indexed(comp, _note(config, "deeper.md", "deeperheron"))
    _move_key(comp, deeper, legacy + CONSOLIDATED_SUFFIX * 2)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    db = _db(comp)
    db.execute(
        "INSERT INTO source_index_receipts(source_file, source_hash, policy, state_hash) "
        "VALUES (?, 'h', 'p', 's')",
        (key,),
    )
    db.commit()
    chunk_id = db.execute(
        "SELECT id FROM chunks WHERE source_file=?", (legacy + CONSOLIDATED_SUFFIX,)
    ).fetchone()[0]
    assert not await _found(comp, "chainheron")
    await close_components(comp)

    comp = await _open(config)
    try:
        chain = (legacy + CONSOLIDATED_SUFFIX, legacy + CONSOLIDATED_SUFFIX * 2)
        folded = (key + CONSOLIDATED_SUFFIX, key + CONSOLIDATED_SUFFIX * 2)
        assert _keys(comp, *chain, *folded) == set(chain)
        assert _reason(comp, legacy) == REDACTION_BLOCKED_HOLD
        assert not await _found(comp, "chainheron")
        assert await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_store_opens_when_another_writer_holds_the_lock_and_moves_next_time(
    config, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    comp = await _open(config)
    key = await _indexed(comp, _note(config, "café.md", "lockedheron"))
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    await close_components(comp)

    from memtomem.storage import sqlite_backend

    real = sqlite_backend.rekey_legacy_source_keys

    def with_another_writer(db: sqlite3.Connection):
        # After ``create_tables`` committed, right before the move: another
        # writer takes the lock. The wait is shortened only for this call.
        other = sqlite3.connect(config.storage.sqlite_path)
        other.execute("BEGIN IMMEDIATE")
        (timeout,) = db.execute("PRAGMA busy_timeout").fetchone()
        db.execute("PRAGMA busy_timeout=50")
        try:
            return real(db)
        finally:
            db.execute(f"PRAGMA busy_timeout={int(timeout)}")
            other.rollback()
            other.close()

    monkeypatch.setattr(sqlite_backend, "rekey_legacy_source_keys", with_another_writer)
    with caplog.at_level(logging.WARNING):
        comp = await _open(config)
    try:
        assert any("next start" in r.getMessage() for r in caplog.records)
        assert _keys(comp, key, legacy) == {legacy}
        assert await _found(comp, "lockedheron")
    finally:
        await close_components(comp)

    monkeypatch.setattr(sqlite_backend, "rekey_legacy_source_keys", real)
    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {key}
        assert await _found(comp, "lockedheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("child_hold", [None, REDACTION_BLOCKED_HOLD])
async def test_a_policy_key_without_the_suffix_does_not_leave_its_parent_hold(
    config, child_hold
) -> None:
    # The visibility SQL finds a policy-origin row's parent by cutting the
    # suffix's length off its key, whether or not the key ends in the suffix
    # (an import can write such a row). The row and the key its cut names
    # stay where they are: moving the row alone would leave its parent's
    # redaction hold behind. With a hold of its own, the row is hidden and
    # withheld before and after such a move, so the state at the move cannot
    # tell; the link is what keeps it withheld once that hold is released.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    odd = legacy + "x" * len(CONSOLIDATED_SUFFIX)
    source = await _indexed(comp, _note(config, "odd.md", "oddheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    if child_hold is not None:
        _hold(comp, odd, child_hold)
    # An ordinary legacy source beside it still moves.
    plain = await _indexed(comp, _note(config, "naïve.md", "plainheron"))
    _move_key(comp, plain, _nfd(plain))
    chunk_id = _chunk_id(comp, odd)
    assert await _stays_withheld(comp, "oddheron", chunk_id)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        assert _keys(comp, plain, _nfd(plain)) == {plain}
        assert _reason(comp, legacy) == REDACTION_BLOCKED_HOLD
        assert await _stays_withheld(comp, "oddheron", chunk_id)
        if child_hold is not None:
            _release(comp, odd)
            assert await _stays_withheld(comp, "oddheron", chunk_id)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_parent_with_chunks_stays_with_the_suffixless_policy_row_it_names(config) -> None:
    # The other direction: the parent family can move on its own (it has
    # chunks), the child cannot (its folded key holds a receipt). Moving the
    # parent's redaction hold to the folded key would leave the child pointing
    # at a key with nothing under it.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    parent = await _indexed(comp, _note(config, "parent.md", "parentheron"))
    _move_key(comp, parent, legacy)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    odd = legacy + "x" * len(CONSOLIDATED_SUFFIX)
    child = await _indexed(comp, _note(config, "child.md", "childheron"))
    _move_key(comp, child, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, odd, REDACTION_BLOCKED_HOLD)
    db = _db(comp)
    db.execute(
        "INSERT INTO source_index_receipts(source_file, source_hash, policy, state_hash) "
        "VALUES (?, 'h', 'p', 's')",
        (sqlite_helpers.fold_path_form(odd),),
    )
    db.commit()
    chunk_id = _chunk_id(comp, odd)
    assert await _stays_withheld(comp, "childheron", chunk_id)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        assert _reason(comp, legacy) == REDACTION_BLOCKED_HOLD
        _release(comp, odd)
        assert await _stays_withheld(comp, "childheron", chunk_id)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_pair_whose_cut_changes_when_folded_is_not_moved_together(config) -> None:
    # Both ends are movable and would move together, but folding shortens the
    # child's key by one character, so the cut of the folded child names the
    # folded parent minus its last character instead of the folded parent.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    parent = await _indexed(comp, _note(config, "parent.md", "parentheron"))
    _move_key(comp, parent, legacy)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    odd = legacy + "e\u0301" + "x" * (len(CONSOLIDATED_SUFFIX) - 2)
    assert len(odd) == len(legacy) + len(CONSOLIDATED_SUFFIX)
    assert sqlite_helpers.fold_path_form(odd)[: -len(CONSOLIDATED_SUFFIX)] != key
    child = await _indexed(comp, _note(config, "child.md", "childheron"))
    _move_key(comp, child, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, odd, REDACTION_BLOCKED_HOLD)
    chunk_id = _chunk_id(comp, odd)
    assert await _stays_withheld(comp, "childheron", chunk_id)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        _release(comp, odd)
        assert await _stays_withheld(comp, "childheron", chunk_id)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail", ["\x00tail", "\x00" + CONSOLIDATED_SUFFIX], ids=["nul_then_text", "nul_then_suffix"]
)
async def test_a_key_with_a_nul_is_linked_where_sqlite_cuts_it(config, tail) -> None:
    # SQLite's ``length()`` stops at a NUL, so the parent of these keys is
    # ``legacy`` although Python would cut something else. The second ends in
    # the suffix without being the suffix's summary of its parent.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    odd = legacy + "x" * len(CONSOLIDATED_SUFFIX) + tail
    source = await _indexed(comp, _note(config, "odd.md", "nulheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    _hold(comp, odd, REDACTION_BLOCKED_HOLD)
    chunk_id = _chunk_id(comp, odd)
    assert await _stays_withheld(comp, "nulheron", chunk_id)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        assert _reason(comp, legacy) == REDACTION_BLOCKED_HOLD
        _release(comp, odd)
        assert await _stays_withheld(comp, "nulheron", chunk_id)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_key_whose_cut_is_the_empty_key_is_linked_to_it(config) -> None:
    # A key as short as the suffix has the empty string for its parent, and the
    # schema lets a hold sit under the empty key. The folded key is one
    # character shorter and is still linked to ``''``, so a move would keep
    # withholding; the pair is left because the link is not worth a prediction.
    comp = await _open(config)
    odd = "e\u0301" + "x" * (len(CONSOLIDATED_SUFFIX) - 2)
    assert len(odd) == len(CONSOLIDATED_SUFFIX)
    source = await _indexed(comp, _note(config, "odd.md", "emptyheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, "", REDACTION_BLOCKED_HOLD)
    _hold(comp, odd, REDACTION_BLOCKED_HOLD)
    chunk_id = _chunk_id(comp, odd)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        _release(comp, odd)
        assert await _stays_withheld(comp, "emptyheron", chunk_id)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_suffixless_policy_key_whose_cut_names_nothing_still_moves(config) -> None:
    # The link is refused only where the cut names a key the store holds
    # something under; a policy row nothing points at moves like any source.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    odd = _nfd(key) + "x" * len(CONSOLIDATED_SUFFIX)
    source = await _indexed(comp, _note(config, "odd.md", "freeheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {
            sqlite_helpers.fold_path_form(odd)
        }
        assert await _found(comp, "freeheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_failure_to_begin_that_is_not_a_lock_fails_the_open(config, monkeypatch) -> None:
    comp = await _open(config)
    key = await _indexed(comp, _note(config, "café.md", "ioheron"))
    _move_key(comp, key, _nfd(key))
    await close_components(comp)

    from memtomem.storage import sqlite_backend

    real = sqlite_backend.rekey_legacy_source_keys
    error = sqlite3.OperationalError("disk I/O error")
    error.sqlite_errorcode = sqlite3.SQLITE_IOERR

    class FailingBegin:
        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def execute(self, sql: str, *args):
            if sql.startswith("BEGIN"):
                raise error
            return self._db.execute(sql, *args)

        def __getattr__(self, name: str):
            return getattr(self._db, name)

    monkeypatch.setattr(
        sqlite_backend, "rekey_legacy_source_keys", lambda db: real(FailingBegin(db))
    )
    with pytest.raises(StorageStartupError):
        await _open(config)


@pytest.mark.asyncio
async def test_a_row_search_already_hides_stays_withheld_by_id(config) -> None:
    # The policy row has a hold of its own, so ranked search hides it before
    # and after any move. Its parent's redaction hold also withholds it by id.
    # Moving the row with its own hold, away from the parent's, would keep
    # search unchanged and hand the redacted text to a read by id. The row and
    # its parent are endpoints of a cut link, so neither moves; the check
    # against the state after a move is exercised by
    # ``test_a_move_the_visibility_check_undoes_costs_a_few_reads``.
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    odd = legacy + "x" * len(CONSOLIDATED_SUFFIX)
    source = await _indexed(comp, _note(config, "odd.md", "withheldheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, odd, SCAN_MISSING_HOLD)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    chunk_id = _db(comp).execute("SELECT id FROM chunks WHERE source_file=?", (odd,)).fetchone()[0]
    assert not await _found(comp, "withheldheron")
    assert await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    await close_components(comp)

    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        assert not await _found(comp, "withheldheron")
        assert await comp.storage.get_chunk(UUID(chunk_id), exclude_withheld=True) is None
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_one_family_that_must_stay_costs_a_few_reads_not_one_per_family(
    config, monkeypatch
) -> None:
    comp = await _open(config)
    key = norm_path(_note(config, "café.md", "unused"))
    legacy = _nfd(key)
    odd = legacy + "x" * len(CONSOLIDATED_SUFFIX)
    source = await _indexed(comp, _note(config, "odd.md", "stuckheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
    plain = []
    for n in range(7):
        moved = await _indexed(comp, _note(config, f"é{n}.md", f"freeheron{n}"))
        _move_key(comp, moved, _nfd(moved))
        plain.append(moved)
    await close_components(comp)

    from memtomem.storage import legacy_source_keys

    reads = 0
    real = legacy_source_keys._hidden

    def counted(db):
        nonlocal reads
        reads += 1
        return real(db)

    monkeypatch.setattr(legacy_source_keys, "_hidden", counted)
    comp = await _open(config)
    try:
        assert _keys(comp, odd, sqlite_helpers.fold_path_form(odd)) == {odd}
        for moved in plain:
            assert _keys(comp, moved, _nfd(moved)) == {moved}
        # Eight families, one of which must stay: the snapshot, then the whole
        # batch and two halves at each of three halvings, at most. Trying each
        # family alone after the batch would take ten. (This family is refused
        # before any batch, as an endpoint of a cut link, so the count here
        # does not measure the halving; the test below does.)
        assert reads <= 8, reads
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_move_the_visibility_check_undoes_costs_a_few_reads(config, monkeypatch) -> None:
    # The cut of this row's own key names nothing, so no link refuses it up
    # front; the cut of its folded key names a redaction hold, which would
    # withhold it by id after the move. Only the check against the state
    # after the move sees that, and it must find the row among seven ordinary
    # sources without trying each of them alone.
    comp = await _open(config)
    held = norm_path(_note(config, "held.md", "unused"))
    odd = held + "e\u0301" + "x" * (len(CONSOLIDATED_SUFFIX) - 1)
    folded = sqlite_helpers.fold_path_form(odd)
    assert folded[: -len(CONSOLIDATED_SUFFIX)] == held
    assert odd[: -len(CONSOLIDATED_SUFFIX)] != held
    source = await _indexed(comp, _note(config, "odd.md", "undoneheron"))
    _move_key(comp, source, odd, origin=ORIGIN_CONSOLIDATION_POLICY)
    _hold(comp, odd, SCAN_MISSING_HOLD)
    _hold(comp, held, REDACTION_BLOCKED_HOLD)
    plain = []
    for n in range(7):
        moved = await _indexed(comp, _note(config, f"é{n}.md", f"freeheron{n}"))
        _move_key(comp, moved, _nfd(moved))
        plain.append(moved)
    await close_components(comp)

    from memtomem.storage import legacy_source_keys

    reads = 0
    real = legacy_source_keys._hidden

    def counted(db):
        nonlocal reads
        reads += 1
        return real(db)

    monkeypatch.setattr(legacy_source_keys, "_hidden", counted)
    comp = await _open(config)
    try:
        assert _keys(comp, odd, folded) == {odd}
        for moved in plain:
            assert _keys(comp, moved, _nfd(moved)) == {moved}
        assert not await _found(comp, "undoneheron")
        # The snapshot, the batch that fails, and the halves: more than the
        # snapshot and one batch, fewer than one attempt per family.
        assert 2 < reads <= 8, reads
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_two_distinct_files_under_both_spellings_stay_unmoved_on_form_preserving_fs(
    config, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    if not filesystem_keeps_unicode_forms_apart(tmp_path):
        pytest.skip("filesystem folds NFC and NFD spellings together")
    comp = await _open(config)
    try:
        nfd_path = config.indexing.memory_dirs[0] / "work" / unicodedata.normalize("NFD", "café.md")
        nfc_path = config.indexing.memory_dirs[0] / "work" / unicodedata.normalize("NFC", "café.md")
        nfd_path.parent.mkdir(parents=True, exist_ok=True)
        nfd_path.write_text("## Note\n\nnfdheron lives here\n", encoding="utf-8")
        nfc_path.write_text("## Note\n\nnfcheron lives here\n", encoding="utf-8")
        # Index under NFD directly as a pre-folding key, leaving the NFC file distinct on disk.
        sqlite_helpers.FOLDS_UNICODE_FORMS = False
        try:
            legacy = await _indexed(comp, nfd_path)
        finally:
            sqlite_helpers.FOLDS_UNICODE_FORMS = True
        key = sqlite_helpers.fold_path_form(legacy)
        assert legacy != key
    finally:
        await close_components(comp)

    with caplog.at_level(logging.WARNING):
        comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        assert "1 source(s) stored under a legacy key" in caplog.text
        assert await _found(comp, "nfdheron")
        assert not await _found(comp, "nfcheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_legacy_file_without_its_folded_spelling_stays_unmoved_on_form_preserving_fs(
    config, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    if not filesystem_keeps_unicode_forms_apart(tmp_path):
        pytest.skip("filesystem folds NFC and NFD spellings together")
    comp = await _open(config)
    try:
        nfd_path = config.indexing.memory_dirs[0] / "work" / unicodedata.normalize("NFD", "café.md")
        nfd_path.parent.mkdir(parents=True, exist_ok=True)
        nfd_path.write_text("## Note\n\nonlynfdheron lives here\n", encoding="utf-8")
        sqlite_helpers.FOLDS_UNICODE_FORMS = False
        try:
            legacy = await _indexed(comp, nfd_path)
        finally:
            sqlite_helpers.FOLDS_UNICODE_FORMS = True
        key = sqlite_helpers.fold_path_form(legacy)
        assert not Path(key).exists()
    finally:
        await close_components(comp)

    with caplog.at_level(logging.WARNING):
        comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        assert "1 source(s) stored under a legacy key" in caplog.text
        assert await _found(comp, "onlynfdheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("folded_missing", [False, True])
async def test_reopen_skips_legacy_key_when_lstat_probe_rejects_match(
    config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, folded_missing: bool
) -> None:
    from memtomem.storage import legacy_source_keys

    comp = await _open(config)
    key = await _indexed(comp, _note(config, "café.md", "distinctheron"))
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    plain = await _indexed(comp, _note(config, "naïve.md", "movableheron"))
    plain_legacy = _nfd(plain)
    _move_key(comp, plain, plain_legacy)
    await close_components(comp)

    real_lstat = os.lstat

    def fake_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy:
            return SimpleNamespace(st_dev=1, st_ino=101)
        if str(path) == key:
            if folded_missing:
                raise FileNotFoundError(path)
            return SimpleNamespace(st_dev=1, st_ino=202)
        if str(path) in (plain_legacy, plain):
            return SimpleNamespace(st_dev=1, st_ino=303)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", fake_lstat)
    with caplog.at_level(logging.WARNING):
        comp = await _open(config)
    try:
        assert _keys(comp, key, legacy) == {legacy}
        assert _keys(comp, plain, plain_legacy) == {plain}
        assert "1 source(s) stored under a legacy key" in caplog.text
        assert await _found(comp, "distinctheron")
        assert await _found(comp, "movableheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_a_stalled_mount_probe_does_not_block_event_loop_or_other_sources(
    config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from memtomem.storage import legacy_source_keys

    comp = await _open(config)
    key = await _indexed(comp, _note(config, "café.md", "stalledheron"))
    legacy = _nfd(key)
    _move_key(comp, key, legacy)
    plain = await _indexed(comp, _note(config, "naïve.md", "healthyheron"))
    plain_legacy = _nfd(plain)
    _move_key(comp, plain, plain_legacy)
    await close_components(comp)

    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(legacy_source_keys, "_PROBE_TIMEOUT_S", 0.15)
    real_lstat = os.lstat

    def stalling_lstat(path: str | bytes | os.PathLike[str], *args, **kwargs):
        if str(path) == legacy and threading.current_thread().name == "memtomem-legacy-key-probe":
            entered.set()
            release.wait(10)
            return SimpleNamespace(st_dev=1, st_ino=101)
        if str(path) in (plain_legacy, plain):
            return SimpleNamespace(st_dev=1, st_ino=303)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(legacy_source_keys.os, "lstat", stalling_lstat)

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while not entered.is_set():
            await asyncio.sleep(0.01)
        for _ in range(5):
            ticks += 1
            await asyncio.sleep(0.02)

    tick_task = asyncio.create_task(ticker())
    try:
        with caplog.at_level(logging.WARNING):
            comp = await _open(config)
        await tick_task
        assert ticks >= 2
        assert _keys(comp, key, legacy) == {legacy}
        assert _keys(comp, plain, plain_legacy) == {plain}
        assert "timed out" in caplog.text
        assert "1 source(s) stored under a legacy key" in caplog.text
        assert await _found(comp, "stalledheron")
        assert await _found(comp, "healthyheron")
    finally:
        if not tick_task.done():
            tick_task.cancel()
        release.set()
        if "comp" in locals():
            await close_components(comp)
        with legacy_source_keys._stalled_probes_lock:
            threads = list(legacy_source_keys._stalled_probes)
        for t in threads:
            t.join(timeout=2)
        with legacy_source_keys._stalled_probes_lock:
            legacy_source_keys._prune_stalled_probes_locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, RELINKED_HOLD, SCAN_MISSING_HOLD])
async def test_live_reindex_replaces_legacy_rows(config, reason) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        if reason:
            _hold(comp, legacy, reason)
        path.write_text("## Note\n\nnewheron lives here\n", encoding="utf-8")
        stats = await comp.index_engine.index_file(path, force=reason == SCAN_MISSING_HOLD)
        assert not stats.errors, stats
        assert _keys(comp, key, legacy) == {key}
        assert _reason(comp, legacy) is None
        assert not await _found(comp, "oldheron")
        assert await _found(comp, "newheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_reindex_reconciles_split_despite_current_receipt(config) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "éé.md", "currentheron")
        key = await _indexed(comp, path)
        original = _chunk_id(comp, key)
        partial = key.removesuffix("éé.md") + "e\u0301é.md"
        stale = await _indexed(comp, _note(config, "other.md", "staleheron"))
        _move_key(comp, stale, partial)
        _hold(comp, partial, RELINKED_HOLD)
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert _keys(comp, key, partial) == {key}
        assert _reason(comp, partial) is None
        assert _chunk_id(comp, key) == original
        assert not await _found(comp, "staleheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_reindex_leaves_newer_legacy_hold_in_place(config, monkeypatch) -> None:
    from memtomem.errors import RetryableError

    comp = await _open(config)
    try:
        path = _note(config, "café.md", "heldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        _hold(comp, legacy, SCAN_MISSING_HOLD)
        original = comp.storage.get_chunk_index_state

        async def renew_hold(path, *, as_stored):
            state = await original(path, as_stored=as_stored)
            await comp.storage.hold_source(Path(legacy), RELINKED_HOLD, as_stored=True)
            return state

        monkeypatch.setattr(comp.storage, "get_chunk_index_state", renew_hold)
        with pytest.raises(RetryableError, match="visibility changed"):
            await comp.index_engine.index_file(path)
        assert _keys(comp, key, legacy) == {legacy}
        assert _reason(comp, legacy) == RELINKED_HOLD
        assert not await _found(comp, "heldheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_reindex_preserves_identity_and_namespace_then_empties(config) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "sameheron")
        await comp.index_engine.index_file(path, namespace="work")
        key = norm_path(path)
        legacy = _nfd(key)
        original = _chunk_id(comp, key)
        _move_key(comp, key, legacy)
        preview = await comp.index_engine.namespace_decision_for(path)
        assert preview.reason == "preserved"
        assert preview.target == "work"
        assert await comp.index_engine.effective_namespace_for(path) == "work"
        stats = await comp.index_engine.index_file(path, force=True)
        assert not stats.errors, stats
        assert _chunk_id(comp, key) == original
        assert await comp.storage.namespaces_for_source(path) == ["work"]
        _move_key(comp, key, legacy)
        path.write_text("", encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert not _keys(comp, key, legacy)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_lookup_sees_another_writer_without_rescanning_each_file(config) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oneheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        db = _db(comp)
        statements = []
        db.set_trace_callback(statements.append)
        try:
            assert not await comp.storage.source_alias_snapshot(key)
            assert not any("SELECT DISTINCT source_file FROM chunks" in s for s in statements)
        finally:
            db.set_trace_callback(None)
        other = sqlite3.connect(config.storage.sqlite_path)
        try:
            other.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (legacy, key))
            other.commit()
        finally:
            other.close()
        # An uncommitted removal can be the first lookup since the
        # external commit. A local rollback must restore the candidate.
        with pytest.raises(RuntimeError, match="abort"):
            async with comp.storage.transaction():
                db.execute("DELETE FROM chunks WHERE source_file=?", (legacy,))
                # Commit checks use the writer. Preflight reads committed rows.
                comp.storage.check_source_aliases(key, {})
                assert legacy in await comp.storage.source_alias_snapshot(key)
                raise RuntimeError("abort")
        assert legacy in await comp.storage.source_alias_snapshot(key)
        path.write_text("## Note\n\ntwoheron lives here\n", encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert _keys(comp, key, legacy) == {key}
        assert not await _found(comp, "oneheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_reindex_rolls_back_legacy_rebuild_and_release_on_write_error(
    config, monkeypatch
) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oneheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        _hold(comp, legacy, RELINKED_HOLD)
        original = _chunk_id(comp, legacy)
        path.write_text("## Note\n\ntwoheron lives here\n", encoding="utf-8")

        async def fail(*args, **kwargs):
            assert not _keys(comp, key, legacy)
            raise ValueError("failed chunk write")

        monkeypatch.setattr(comp.storage, "upsert_chunks", fail)
        with pytest.raises(ValueError, match="failed chunk write"):
            await comp.index_engine.index_file(path)
        assert _keys(comp, key, legacy) == {legacy}
        assert _chunk_id(comp, legacy) == original
        assert _reason(comp, legacy) == RELINKED_HOLD
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_reindex_keeps_a_hidden_policy_summary_with_its_parent(config) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        summary = await _indexed(comp, _note(config, "summary.md", "hiddenheron"))
        _move_key(comp, key, legacy)
        _move_key(comp, summary, legacy + CONSOLIDATED_SUFFIX, origin=ORIGIN_CONSOLIDATION_POLICY)
        _hold(comp, legacy, REDACTION_BLOCKED_HOLD)
        with pytest.raises(ValueError, match="policy summary"):
            await comp.index_engine.index_file(path)
        assert _reason(comp, legacy) == REDACTION_BLOCKED_HOLD
        assert not await _found(comp, "hiddenheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("heading_hierarchy", '["Changed"]'),
        ("tags", '["changed"]'),
        ("valid_from_unix", 123),
        ("valid_to_unix", 456),
        ("retrieval_context", "changed context"),
    ],
)
async def test_live_reindex_rejects_metadata_changed_after_diff_read(
    config, monkeypatch, column, value
) -> None:
    from memtomem.errors import RetryableError

    comp = await _open(config)
    try:
        path = _note(config, "café.md", "unchangedheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        original = comp.storage.get_chunk_index_state

        async def read_then_change(source, *, as_stored):
            state = await original(source, as_stored=as_stored)
            if str(source) == legacy:
                other = sqlite3.connect(config.storage.sqlite_path)
                try:
                    other.execute(
                        f"UPDATE chunks SET {column}=? WHERE source_file=?", (value, legacy)
                    )
                    other.commit()
                finally:
                    other.close()
            return state

        monkeypatch.setattr(comp.storage, "get_chunk_index_state", read_then_change)
        with pytest.raises(RetryableError, match="Source rows or visibility changed"):
            await comp.index_engine.index_file(path)
        assert _keys(comp, key, legacy) == {legacy}
        assert (
            _db(comp)
            .execute("SELECT 1 FROM source_index_receipts WHERE source_file=?", (key,))
            .fetchone()
            is None
        )
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_live_snapshot_reads_only_committed_spellings(config) -> None:
    comp = await _open(config)
    try:
        key = await _indexed(comp, _note(config, "café.md", "oneheron"))
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        before = await comp.storage.source_alias_snapshot(key)
        assert legacy in before
        async with comp.storage.transaction():
            _db(comp).execute("UPDATE chunks SET source_file=? WHERE source_file=?", (key, legacy))
            assert await comp.storage.source_alias_snapshot(key) == before
        assert not await comp.storage.source_alias_snapshot(key)
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [False, True])
async def test_existing_nfd_entry_must_be_the_same_file(config, link) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        if Path(legacy).exists():
            pytest.skip("volume folds Unicode")
        _move_key(comp, key, legacy)
        if link:
            try:
                Path(legacy).symlink_to(path)
            except OSError:
                pytest.skip("symlinks unavailable")
        else:
            Path(legacy).write_bytes(path.read_bytes())
        path.write_text("## New\n\nnewheron\n", encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert not stats.errors, stats
        assert _keys(comp, key, legacy) == {key, legacy}
        assert await _found(comp, "oldheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_nfd_read_cannot_replace_a_distinct_nfc_file(config, tmp_path) -> None:
    from memtomem.errors import RetryableError

    if not filesystem_keeps_unicode_forms_apart(tmp_path):
        pytest.skip("filesystem folds NFC and NFD spellings together")
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "nfcheron")
        key = await _indexed(comp, path)
        alternate = path.with_name("CAFÉ.md")
        if not alternate.exists():
            alternate.hardlink_to(path)
        _move_key(comp, key, str(alternate))
        nfd = Path(_nfd(key))
        nfd.write_text("## Other\n\nnfdheron\n", encoding="utf-8")
        with pytest.raises(RetryableError):
            await comp.index_engine.index_file(nfd, force=True)
        assert _keys(comp, key, str(alternate)) == {str(alternate)}
        assert await _found(comp, "nfcheron")
        assert not await _found(comp, "nfdheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_policy_parent_without_chunks_in_a_third_unicode_form(config) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron", folder="résumé")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        parent = str(Path(key).with_name("cafe\u0301.md"))
        assert parent not in (key, legacy)
        summary = await _indexed(comp, _note(config, "summary.md", "hiddenheron"))
        _move_key(comp, key, legacy)
        _move_key(comp, summary, parent + CONSOLIDATED_SUFFIX, origin=ORIGIN_CONSOLIDATION_POLICY)
        _hold(comp, parent, REDACTION_BLOCKED_HOLD)
        with pytest.raises(ValueError, match="policy summary"):
            await comp.index_engine.index_file(path)
        assert _keys(comp, key, legacy, parent) == {legacy}
        assert not await _found(comp, "hiddenheron")
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["BA", "AB", "BC"])
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("extract_entities", [False, True])
async def test_split_repeated_body_rebuilds_at_final_lines(
    config, order, force, extract_entities
) -> None:
    comp = await _open(config)
    try:
        comp.index_engine._config.min_chunk_tokens = 0
        path = _note(config, "café.md", "placeholder")
        other = path.with_name("second.md")

        def sections(names: str) -> str:
            return "\n".join(f"## {name}\n\nsame body here\n" for name in names)

        path.write_text(sections("A"), encoding="utf-8")
        other.write_text(sections("B"), encoding="utf-8")
        key = await _indexed(comp, path)
        staged = await _indexed(comp, other)
        legacy = _nfd(key)
        _move_key(comp, staged, legacy)
        a, b = _chunk_id(comp, key), _chunk_id(comp, legacy)
        db = _db(comp)
        assert [r[0] for r in db.execute("SELECT start_line FROM chunks")] == [1, 1]
        db.execute("UPDATE chunks SET access_count=7, use_count=3 WHERE id=?", (b,))
        db.execute(
            "INSERT INTO access_log(chunk_id,action,created_at) VALUES (?, 'read', 'now')", (b,)
        )
        db.execute(
            "INSERT INTO chunk_links(source_id,target_id,namespace_target,created_at) VALUES (?,?,'default','now')",
            (a, b),
        )
        db.execute(
            "INSERT INTO chunk_relations(source_id,target_id,created_at) VALUES (?,?,'now')", (b, a)
        )
        db.execute(
            "INSERT INTO canonical_entities(id,canonical_name,entity_type,created_at) "
            "VALUES ('entity','heron','bird','now')"
        )
        db.execute(
            "INSERT INTO memory_assertions(id,subject_entity_id,predicate,object_value,"
            "source_chunk_id,recorded_at,extractor_version) "
            "VALUES ('fact','entity','has','wings',?,'now','1')",
            (b,),
        )
        # A scan can find entities that regex extraction cannot reproduce.
        comp.index_engine._config.extract_entities = extract_entities
        db.executemany(
            "INSERT INTO chunk_entities(chunk_id,entity_type,entity_value,confidence,position,created_at) "
            "VALUES (?, 'person', ?, 0.85, 2, 'now')",
            [(a, "Alice"), (b, "Bob")],
        )
        entity_sql = "SELECT * FROM chunk_entities ORDER BY id"
        entities = [tuple(row) for row in db.execute(entity_sql)]
        db.commit()
        path.write_text(sections(order), encoding="utf-8")
        stats = await comp.index_engine.index_file(path, force=force)
        assert not stats.errors, stats
        assert stats.indexed_chunks == 2
        assert _keys(comp, key, legacy) == {key}
        rows = db.execute("SELECT id,start_line FROM chunks ORDER BY start_line").fetchall()
        assert [tuple(r) for r in rows] == [
            (b if name == "B" else a, 1 + 4 * i) for i, name in enumerate(order)
        ]
        assert tuple(
            db.execute("SELECT access_count,use_count FROM chunks WHERE id=?", (b,)).fetchone()
        ) == (7, 3)
        assert db.execute("SELECT chunk_id FROM access_log").fetchone()[0] == b
        assert tuple(db.execute("SELECT source_id,target_id FROM chunk_links").fetchone()) == (a, b)
        assert tuple(db.execute("SELECT source_id,target_id FROM chunk_relations").fetchone()) == (
            b,
            a,
        )
        assert (
            db.execute("SELECT source_chunk_id FROM memory_assertions WHERE id='fact'").fetchone()[
                0
            ]
            == b
        )
        assert [tuple(row) for row in db.execute(entity_sql)] == entities
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert len(await comp.storage.bm25_search("body")) == 2
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_rebuild_refuses_to_orphan_a_link(config, empty) -> None:
    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        other = await _indexed(comp, _note(config, "other.md", "otherheron"))
        original = _chunk_id(comp, legacy)
        db = _db(comp)
        db.execute(
            "INSERT INTO chunk_links(source_id,target_id,namespace_target,created_at) VALUES (?,?,'default','now')",
            (original, _chunk_id(comp, other)),
        )
        db.commit()
        path.write_text("" if empty else "## Other\n\nnewheron\n", encoding="utf-8")
        with pytest.raises(ValueError, match="linked chunk identities"):
            await comp.index_engine.index_file(path)
        assert _chunk_id(comp, legacy) == original
        assert db.execute("SELECT source_id FROM chunk_links").fetchone()[0] == original
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_incomplete_rebuild_restores_legacy_rows_and_links(config, monkeypatch) -> None:
    from memtomem.errors import RetryableError

    comp = await _open(config)
    try:
        path = _note(config, "café.md", "oldheron")
        key = await _indexed(comp, path)
        legacy = _nfd(key)
        _move_key(comp, key, legacy)
        _hold(comp, legacy, RELINKED_HOLD)
        other = await _indexed(comp, _note(config, "other.md", "otherheron"))
        original = _chunk_id(comp, legacy)
        db = _db(comp)
        db.execute(
            "INSERT INTO chunk_links(source_id,target_id,namespace_target,created_at) VALUES (?,?,'default','now')",
            (original, _chunk_id(comp, other)),
        )
        db.commit()
        upsert = comp.storage.upsert_chunks

        async def incomplete(*args, **kwargs):
            assert not _keys(comp, key, legacy)
            await upsert(*args, **kwargs)
            return 0

        with monkeypatch.context() as patch:
            patch.setattr(comp.storage, "upsert_chunks", incomplete)
            with pytest.raises(RetryableError, match="Incomplete Unicode"):
                await comp.index_engine.index_file(path)
        assert _keys(comp, key, legacy) == {legacy}
        assert _reason(comp, legacy) == RELINKED_HOLD
        assert db.execute("SELECT source_id FROM chunk_links").fetchone()[0] == original
        assert not (await comp.index_engine.index_file(path)).errors
        assert _chunk_id(comp, key) == original
        assert db.execute("SELECT source_id FROM chunk_links").fetchone()[0] == original
        assert _reason(comp, legacy) is None
    finally:
        await close_components(comp)


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_split_mixed_namespaces_refuse_implicit_rebuild(config, force) -> None:
    from memtomem.indexing.namespace_resolver import NamespaceMixedUnderForceError

    comp = await _open(config)
    try:
        engine = comp.index_engine
        engine._config.min_chunk_tokens = 0
        path = _note(config, "café.md", "first")
        other = path.with_name("other.md")
        path.write_text("## A\n\nfirst body\n", encoding="utf-8")
        other.write_text("## B\n\nsecond body\n", encoding="utf-8")
        assert (await engine.index_file(path, namespace="work")).indexed_chunks == 1
        assert (await engine.index_file(other, namespace="personal")).indexed_chunks == 1
        key = norm_path(path)
        legacy = _nfd(key)
        _move_key(comp, norm_path(other), legacy)
        path.write_text("## A\n\nfirst body\n\n## B\n\nsecond body\n", encoding="utf-8")
        sql = "SELECT id,source_file,namespace FROM chunks ORDER BY namespace"
        before = [tuple(row) for row in _db(comp).execute(sql)]
        assert [(k, ns) for _, k, ns in before] == [(legacy, "personal"), (key, "work")]
        with pytest.raises(NamespaceMixedUnderForceError, match="personal, work") as exc:
            await engine.index_file(path, force=force)
        if not force:
            assert "forced re-index" not in str(exc.value).lower()
            assert "--namespace" in str(exc.value)
        preview = await engine.namespace_decision_for(path, force=force)
        assert preview.reason == "mixed_force_refused"
        assert preview.stored == ("personal", "work")
        assert [tuple(row) for row in _db(comp).execute(sql)] == before
    finally:
        await close_components(comp)


@pytest.mark.asyncio
async def test_rebuild_extracts_entities_only_for_new_content(config) -> None:
    comp = await _open(config)
    try:
        engine = comp.index_engine
        engine._config.min_chunk_tokens = 0
        engine._config.extract_entities = True
        path = _note(config, "café.md", "first")
        key = await _indexed(comp, path)
        original = _chunk_id(comp, key)
        _move_key(comp, key, _nfd(key))
        db = _db(comp)
        db.execute(
            "INSERT INTO chunk_entities(chunk_id,entity_type,entity_value,created_at) "
            "VALUES (?, 'concept', 'scan result', 'now')",
            (original,),
        )
        db.commit()
        with path.open("a", encoding="utf-8") as stream:
            stream.write("\n## Added\n\nWe use Python for this project.\n")
        stats = await engine.index_file(path)
        assert not stats.errors, stats
        assert stats.indexed_chunks == 2
        rows = db.execute("SELECT id,source_file FROM chunks").fetchall()
        assert len(rows) == 2
        assert {row[1] for row in rows} == {key}
        assert original in {row[0] for row in rows}
        entities = dict(db.execute("SELECT entity_value,chunk_id FROM chunk_entities"))
        assert entities["scan result"] == original
        assert entities["Python"] != original
    finally:
        await close_components(comp)
