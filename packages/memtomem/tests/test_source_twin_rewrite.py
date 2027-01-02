"""A rewrite never removes lines from a file the store holds under two spellings (#3408).

On a case-insensitive volume ``memories/a.md`` and ``MEMORIES/a.md`` are one
file. Indexed through both, the store holds its lines under two keys, and a
delete through one used to take the lines out of the only real file while the
other key's rows kept serving them. ``IndexEngine.rewrite_refusal`` now refuses
such a rewrite; the Sources tab's index-only delete is the way out.

The second spelling is seeded by re-keying rows, not by indexing two
spellings: on Windows ``resolve()`` may already return one spelling, and how a
store came to hold two is not what this file tests. Every test runs on a real
BM25-only store.
"""

from __future__ import annotations

import asyncio
import os
import threading
import unicodedata
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools.memory_crud import mem_delete, mem_edit
from memtomem.storage import sqlite_helpers
from memtomem.storage.sqlite_helpers import (
    _source_identity,
    source_twins,
    twin_candidates,
)
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

_NOTE = "## Plans\n\nheron rotation plan\n\n## Later\n\nsecond heron item\n"


def _case_insensitive(base: Path) -> bool:
    probe = base / "CaseProbe"
    probe.mkdir(exist_ok=True)
    try:
        return (base / "caseprobe").exists()
    finally:
        probe.rmdir()


@pytest.fixture
def case_insensitive(tmp_path: Path) -> None:
    if not _case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive volume (macOS, Windows)")


def _respelled(target: Path) -> str:
    """``target`` with its parent directory's name in upper case: the same file here."""
    return str(target.parent.parent / target.parent.name.upper() / target.name)


async def _twinned(comp, target: Path, second: str) -> None:
    """Index ``target``, then give the store a second set of rows under ``second``."""
    target.write_text(_NOTE, encoding="utf-8")
    stats = await comp.index_engine.index_file(target)
    assert not stats.errors, stats.errors
    # Seed pre-#3409 rows without asking the indexer to create a twin.
    staged = target.with_name("staged.md")
    staged.write_bytes(target.read_bytes())
    stats = await comp.index_engine.index_file(staged)
    assert not stats.errors, stats.errors
    staged.unlink()
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (second, str(staged)))
    db.commit()
    assert _counts(comp) == {str(target): 2, second: 2}


def _counts(comp) -> dict[str, int]:
    rows = (
        comp.storage._get_db()
        .execute("SELECT source_file, COUNT(*) FROM chunks GROUP BY source_file")
        .fetchall()
    )
    return {row[0]: row[1] for row in rows}


def _chunk_id(comp, key: str, needle: str = "rotation") -> str:
    row = (
        comp.storage._get_db()
        .execute(
            "SELECT id FROM chunks WHERE source_file=? AND content LIKE ?", (key, f"%{needle}%")
        )
        .fetchone()
    )
    assert row is not None, key
    return row[0]


def _web_client(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.state.project_root = None
    app.state.csrf_enforce = False
    app.dependency_overrides[require_configured] = lambda: None
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    )


def _moved_on_this_platform(key: str) -> bool:
    """Whether the key is refused as relinked before the twin check is reached.

    On Windows ``resolve()`` returns the on-disk spelling, so a key in another
    case no longer resolves to itself there; on macOS it does.
    """
    return sqlite_helpers.stored_key_moved(key)


# ---------------------------------------------------------------------------
# The twin predicate
# ---------------------------------------------------------------------------


def test_candidates_are_caseless_equal_keys_in_a_fixed_order() -> None:
    key = "/m/notes/café.md"
    stored = [
        "/m/NOTES/café.md",
        "/m/notes/" + unicodedata.normalize("NFD", "café.md"),
        "/m/Notes/CAFÉ.md",
        key,
        "/m/notes/cafe.md",
        "/m/other/café.md",
    ]
    assert twin_candidates(key, stored) == sorted(
        [
            "/m/NOTES/café.md",
            "/m/notes/" + unicodedata.normalize("NFD", "café.md"),
            "/m/Notes/CAFÉ.md",
        ]
    )
    assert twin_candidates(key, list(reversed(stored))) == twin_candidates(key, stored)


def test_candidates_include_letters_that_only_upper_casing_matches() -> None:
    # Dotless i folds to itself but upper-cases to I, as NTFS compares names.
    assert "ı".casefold() != "i" and "ı".upper() == "I"
    assert twin_candidates("/m/I.md", ["/m/ı.md"]) == ["/m/ı.md"]


def test_a_dotless_i_spelling_is_a_twin_where_the_volume_says_so(tmp_path: Path) -> None:
    """Measured on the volume, not assumed: NTFS is expected to name one entry here."""
    target = tmp_path / "I.md"
    target.write_text("x", encoding="utf-8")
    other = tmp_path / "ı.md"
    try:
        same = other.exists() and os.path.samefile(target, other)
    except (OSError, ValueError):
        same = False
    if not same:
        pytest.skip("this volume keeps I.md and ı.md apart")
    assert source_twins(str(target), [str(other)]) == [str(other)]


@pytest.mark.skipif(os.name != "nt", reason="separator folding is Windows-only")
def test_candidates_fold_separators_on_windows() -> None:
    assert twin_candidates("C:\\m\\a.md", ["C:/M/a.md"]) == ["C:/M/a.md"]


def test_a_case_spelling_of_one_file_is_a_twin(tmp_path: Path, case_insensitive) -> None:
    target = tmp_path / "memories" / "a.md"
    target.parent.mkdir()
    target.write_text("x", encoding="utf-8")
    second = _respelled(target)
    assert source_twins(str(target), [second, str(target)]) == [second]
    assert source_twins(second, [str(target)]) == [str(target)]


def test_two_files_with_caseless_equal_names_are_not_twins(tmp_path: Path) -> None:
    if _case_insensitive(tmp_path):
        pytest.skip("needs a case-sensitive volume (Linux)")
    lower = tmp_path / "notes" / "a.md"
    upper = tmp_path / "NOTES" / "a.md"
    for path in (lower, upper):
        path.parent.mkdir()
        path.write_text("x", encoding="utf-8")
    assert twin_candidates(str(lower), [str(upper)]) == [str(upper)]
    assert source_twins(str(lower), [str(upper)]) == []


def test_a_caseless_match_alone_is_not_a_twin(tmp_path: Path, monkeypatch) -> None:
    """Two distinct files are never twins, whatever the string prefilter says.

    Runs on every platform: the prefilter is widened so two unrelated files are
    candidates, and only the on-disk identity can tell them apart.
    """
    first = tmp_path / "a.md"
    other = tmp_path / "b.md"
    for path in (first, other):
        path.write_text("x", encoding="utf-8")
    monkeypatch.setattr(sqlite_helpers, "_caseless", lambda key: "")
    assert twin_candidates(str(first), [str(other)]) == [str(other)]
    assert source_twins(str(first), [str(other)]) == []


def test_identity_does_not_follow_a_leaf_symlink(tmp_path: Path) -> None:
    target = tmp_path / "a.md"
    target.write_text("x", encoding="utf-8")
    link = tmp_path / "link.md"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks not permitted here")
    assert _source_identity(str(link)) is not None
    assert _source_identity(str(link)) != _source_identity(str(target))


def test_a_path_that_cannot_be_stat_ed_has_no_twin(tmp_path: Path, monkeypatch) -> None:
    present = tmp_path / "a.md"
    present.write_text("x", encoding="utf-8")
    candidate = str(tmp_path / "A.MD")
    assert twin_candidates(str(present), [candidate]) == [candidate]
    real_lstat = os.lstat

    def lstat(path):
        if str(path) == candidate:
            raise FileNotFoundError(path)
        return real_lstat(path)

    monkeypatch.setattr(sqlite_helpers.os, "lstat", lstat)
    assert source_twins(str(present), [candidate]) == []
    # The key's own side: a key whose file is gone has no identity to share.
    gone = str(tmp_path / "gone.md")
    assert twin_candidates(gone, [str(tmp_path / "GONE.md")]) == [str(tmp_path / "GONE.md")]
    assert source_twins(gone, [str(tmp_path / "GONE.md")]) == []


def test_a_zero_inode_is_no_identity(tmp_path: Path, monkeypatch, case_insensitive) -> None:
    target = tmp_path / "memories" / "a.md"
    target.parent.mkdir()
    target.write_text("x", encoding="utf-8")
    real_lstat = os.lstat
    monkeypatch.setattr(
        sqlite_helpers.os,
        "lstat",
        lambda p: SimpleNamespace(st_dev=real_lstat(p).st_dev, st_ino=0),
    )
    assert source_twins(str(target), [_respelled(target)]) == []


# ---------------------------------------------------------------------------
# The rewrite surfaces
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mcp_delete_and_edit_refuse_through_either_spelling(
    bm25_only_components, case_insensitive
) -> None:
    comp, mem_dir = bm25_only_components
    target = mem_dir / "a.md"
    second = _respelled(target)
    await _twinned(comp, target, second)
    before = target.read_bytes()
    ctx = StubCtx(AppContext.from_components(comp))

    for key in (str(target), second):
        chunk_id = _chunk_id(comp, key)
        deleted = await mem_delete(chunk_id=chunk_id, ctx=ctx)
        edited = await mem_edit(chunk_id=chunk_id, new_content="revised", ctx=ctx)
        for result in (deleted, edited):
            assert result.startswith("Error:"), result
            if _moved_on_this_platform(key):
                assert "now resolves to another file" in result
            else:
                assert "under two spellings of its path" in result
                assert str(target) in result and second in result
                assert "Sources tab of the web UI" in result

    assert target.read_bytes() == before
    assert _counts(comp) == {str(target): 2, second: 2}


@pytest.mark.asyncio
async def test_web_delete_and_edit_refuse_without_naming_host_paths(
    bm25_only_components, case_insensitive
) -> None:
    comp, mem_dir = bm25_only_components
    target = mem_dir / "a.md"
    second = _respelled(target)
    await _twinned(comp, target, second)
    before = target.read_bytes()
    chunk_id = _chunk_id(comp, str(target))

    async with _web_client(comp) as client:
        edited = await client.patch(f"/api/chunks/{chunk_id}", json={"new_content": "revised"})
        deleted = await client.delete(f"/api/chunks/{chunk_id}")

    for resp in (edited, deleted):
        assert resp.status_code == 409, resp.text
        message = resp.json()["detail"]["message"]
        assert "a.md is indexed under two spellings of its path" in message
        assert "Sources tab" in message
        assert str(mem_dir) not in resp.text and str(mem_dir.parent) not in resp.text
    assert target.read_bytes() == before
    assert _counts(comp) == {str(target): 2, second: 2}


@pytest.mark.asyncio
async def test_the_sources_tab_removes_one_spelling_and_then_a_delete_works(
    bm25_only_components, case_insensitive
) -> None:
    comp, mem_dir = bm25_only_components
    target = mem_dir / "a.md"
    second = _respelled(target)
    await _twinned(comp, target, second)
    before = target.read_bytes()

    async with _web_client(comp) as client:
        listed = await client.get("/api/sources", params={"limit": 10000})
        assert listed.status_code == 200, listed.text
        assert second in {s["path"] for s in listed.json()["sources"]}
        removed = await client.delete("/api/sources", params={"path": second})
        assert removed.status_code == 200, removed.text

    assert target.read_bytes() == before
    assert _counts(comp) == {str(target): 2}

    ctx = StubCtx(AppContext.from_components(comp))
    result = await mem_delete(chunk_id=_chunk_id(comp, str(target)), ctx=ctx)
    assert not result.startswith("Error:"), result
    assert "heron rotation plan" not in target.read_text(encoding="utf-8")
    assert "second heron item" in target.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_project_local_twin_is_refused_and_told_the_way_out(
    bm25_only_components, tmp_path: Path, monkeypatch, case_insensitive
) -> None:
    """The tab hides a project's local tier, so the text says what to do then too."""
    comp, _ = bm25_only_components
    root = tmp_path / "proj"
    (root / ".git").mkdir(parents=True)
    local = (root / ".memtomem" / "memories.local").resolve()
    local.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [local]
    target = local / "a.md"
    second = str(local / target.name.upper())
    await _twinned(comp, target, second)
    before = target.read_bytes()
    # A project_local row is visible by id only inside its project.
    monkeypatch.chdir(root)
    ctx = StubCtx(AppContext.from_components(comp))

    result = await mem_delete(chunk_id=_chunk_id(comp, str(target)), ctx=ctx)

    assert "under two spellings of its path" in result
    assert "If the Sources tab of the web UI (mm web) lists either spelling" in result
    assert "if it lists neither, edit the file directly instead" in result
    assert target.read_bytes() == before
    assert _counts(comp) == {str(target): 2, second: 2}


@pytest.mark.asyncio
async def test_a_key_whose_own_rows_just_went_is_still_refused(
    bm25_only_components, case_insensitive
) -> None:
    comp, mem_dir = bm25_only_components
    target = mem_dir / "a.md"
    second = _respelled(target)
    await _twinned(comp, target, second)
    # An index-only delete takes no sidecar lock, so a rewrite that fetched its
    # chunk before can reach the gate with no rows of its own left.
    await comp.storage.delete_by_source(target, as_stored=True)
    assert _counts(comp) == {second: 2}

    detail = await comp.index_engine.rewrite_refusal(str(target), op="delete")

    assert detail is not None and "under two spellings of its path" in detail


@pytest.mark.asyncio
async def test_a_legacy_nfd_key_is_a_twin_and_the_tab_removes_only_it(
    bm25_only_components, monkeypatch
) -> None:
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, mem_dir = bm25_only_components
    target = mem_dir / unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", str(target))
    assert nfd != str(target)
    await _twinned(comp, target, nfd)
    # On a volume that distinguishes the two spellings, give them one inode.
    if not Path(nfd).exists():
        Path(nfd).hardlink_to(target)
    assert _chunk_id(comp, str(target)) != _chunk_id(comp, nfd)
    before = target.read_bytes()
    ctx = StubCtx(AppContext.from_components(comp))

    result = await mem_delete(chunk_id=_chunk_id(comp, str(target)), ctx=ctx)
    assert "under two spellings of its path" in result

    async with _web_client(comp) as client:
        removed = await client.delete("/api/sources", params={"path": nfd})
    assert removed.status_code == 200, removed.text
    assert _counts(comp) == {str(target): 2}
    assert target.read_bytes() == before


@pytest.mark.asyncio
async def test_the_key_list_is_read_before_the_gate_suspends(
    bm25_only_components, monkeypatch, case_insensitive
) -> None:
    """A twin written in another task's open transaction is not seen (#3408).

    ``rewrite_refusal`` reads on the idle writer, which is valid only until its
    next ``await``. While it awaits ``stored_key_moved``, another task opens a
    transaction and re-keys one row to the second spelling without committing.
    """
    comp, mem_dir = bm25_only_components
    target = mem_dir / "a.md"
    target.write_text(_NOTE, encoding="utf-8")
    stats = await comp.index_engine.index_file(target)
    assert not stats.errors, stats.errors
    second = _respelled(target)
    one_row = _chunk_id(comp, str(target), "second")

    entered = threading.Event()
    release = threading.Event()
    real_moved = sqlite_helpers.stored_key_moved

    def paused_moved(key: str) -> bool:
        entered.set()
        assert release.wait(10)
        return real_moved(key)

    monkeypatch.setattr(sqlite_helpers, "stored_key_moved", paused_moved)
    gate = asyncio.create_task(comp.index_engine.rewrite_refusal(str(target), op="delete"))
    await asyncio.to_thread(entered.wait, 10)

    async with comp.storage.transaction():
        comp.storage._get_db().execute(
            "UPDATE chunks SET source_file=? WHERE id=?", (second, one_row)
        )
        release.set()
        detail = await gate
        assert detail is None, detail

    monkeypatch.setattr(sqlite_helpers, "stored_key_moved", real_moved)
    assert _counts(comp) == {str(target): 1, second: 1}
    detail = await comp.index_engine.rewrite_refusal(str(target), op="delete")
    assert detail is not None and "under two spellings of its path" in detail


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_reindex_leaves_other_case_rows_untouched(bm25_only_components, monkeypatch, empty):
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target, other = root / "note.md", root / "NOTE.md"
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    original = _chunk_id(comp, str(other))
    target.write_text("" if empty else "## Changed\n\nfresh text\n", encoding="utf-8")
    stats = await comp.index_engine.index_file(target)
    assert not stats.errors, stats
    assert _chunk_id(comp, str(other)) == original
    assert _counts(comp) == {str(other): 2, **({} if empty else {str(target): 1})}
    assert not await comp.storage.get_held_sources()


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_alias_change_while_diffing_retries(bm25_only_components, monkeypatch, existing):
    from memtomem.errors import RetryableError

    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target = root / "café.md"
    other = Path(unicodedata.normalize("NFD", str(target)))
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    db = comp.storage._get_db()
    if not existing:
        db.execute("UPDATE chunks SET source_file='staged' WHERE source_file=?", (str(other),))
        db.commit()
    original = comp.storage.get_chunk_index_state

    async def concurrent_write(path, *, as_stored):
        state = await original(path, as_stored=as_stored)
        if existing:
            db.execute("UPDATE chunks SET tags=? WHERE source_file=?", ('["new"]', str(other)))
        else:
            db.execute("UPDATE chunks SET source_file=? WHERE source_file='staged'", (str(other),))
        db.commit()
        return state

    monkeypatch.setattr(comp.storage, "get_chunk_index_state", concurrent_write)
    with pytest.raises(RetryableError, match="visibility changed"):
        await comp.index_engine.index_file(target, force=True)
    assert _counts(comp) == {str(target): 2, str(other): 2}


@pytest.mark.asyncio
async def test_import_refuses_an_alternate_source_spelling(bm25_only_components, tmp_path):
    from memtomem.tools.export_import import export_chunks, import_chunks

    comp, root = bm25_only_components
    target = root / "note.md"
    other = root / "NOTE.md"
    target.write_text(_NOTE, encoding="utf-8")
    assert not (await comp.index_engine.index_file(target)).errors
    bundle = tmp_path / "export.json"
    await export_chunks(comp.storage, output_path=bundle)
    if not other.exists():
        os.link(target, other)
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file=?", (str(other),))
    db.commit()
    stats = await import_chunks(comp.storage, comp.embedder, bundle, on_conflict="duplicate")
    assert stats.failed_chunks == 2
    assert _counts(comp) == {str(other): 2}


@pytest.mark.asyncio
async def test_redaction_block_hides_both_spellings_until_clean_reindex(
    bm25_only_components, monkeypatch
):
    from memtomem.indexing.engine import PrivacyRejection

    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target = root / "café.md"
    other = Path(unicodedata.normalize("NFD", str(target)))
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file='staged' WHERE source_file=?", (str(other),))
    db.commit()
    hold = comp.index_engine._hold_waiting

    async def late_import(*args, **kwargs):
        db.execute("UPDATE chunks SET source_file=? WHERE source_file='staged'", (str(other),))
        db.commit()
        return await hold(*args, **kwargs)

    monkeypatch.setattr(comp.index_engine, "_hold_waiting", late_import)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    target.write_text(f"## Credentials\n\naws key {secret}\n", encoding="utf-8")
    with pytest.raises(PrivacyRejection):
        await comp.index_engine.index_file(target)
    assert not await comp.storage.bm25_search("heron")
    target.write_text(_NOTE, encoding="utf-8")
    assert not (await comp.index_engine.index_file(target)).errors
    assert not await comp.storage.get_held_sources()
    assert len(await comp.storage.bm25_search("heron")) == 2


@pytest.mark.asyncio
async def test_batch_cannot_create_both_spellings_together(
    bm25_only_components, tmp_path, monkeypatch
):
    from memtomem.tools.export_import import import_chunks
    from test_import_provenance_gate import _record, _write_bundle

    comp, root = bm25_only_components
    target, other = root / "note.md", root / "NOTE.md"
    target.write_text(_NOTE, encoding="utf-8")
    if not other.exists():
        os.link(target, other)
    if sqlite_helpers.norm_path(target) == sqlite_helpers.norm_path(other):
        pytest.skip("both inputs normalize to one key")
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    # Warm an empty lookup so only the insert triggers can teach it either key.
    assert not await comp.storage.source_alias_snapshot(str(target))
    bundle = _write_bundle(
        tmp_path / "both.json",
        [
            _record("first heron", source=str(target)),
            _record("second heron", source=str(other)),
        ],
    )
    result = await import_chunks(comp.storage, comp.embedder, bundle)
    assert result.failed_chunks == 2
    assert not _counts(comp)


@pytest.mark.asyncio
async def test_metadata_write_on_existing_twins_is_not_an_import(bm25_only_components):
    comp, root = bm25_only_components
    target, other = root / "note.md", root / "NOTE.md"
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    uid = UUID(_chunk_id(comp, str(target)))
    chunk = await comp.storage.get_chunk(uid)
    chunk = replace(chunk, metadata=replace(chunk.metadata, tags=("updated",)))
    await comp.storage.upsert_chunks([chunk])
    assert (await comp.storage.get_chunk(uid)).metadata.tags == ("updated",)
    assert _counts(comp) == {str(target): 2, str(other): 2}


@pytest.mark.asyncio
async def test_empty_file_cannot_delete_a_project_alias(bm25_only_components, monkeypatch):
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target = root / "café.md"
    other = Path(unicodedata.normalize("NFD", str(target)))
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    db = comp.storage._get_db()
    db.execute(
        "UPDATE chunks SET scope='project_local', project_root=? WHERE source_file=?",
        (str(root.parent), str(other)),
    )
    db.commit()
    target.write_text("", encoding="utf-8")
    stats = await comp.index_engine.index_file(target)
    assert stats.errors and stats.scope_held
    assert _counts(comp) == {str(target): 2, str(other): 2}


@pytest.mark.asyncio
async def test_reconciliation_rechecks_the_inode_read(bm25_only_components, monkeypatch):
    from memtomem.errors import RetryableError

    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target = root / "café.md"
    other = Path(unicodedata.normalize("NFD", str(target)))
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    state_for_key = comp.storage.get_chunk_index_state

    async def replace_after_read(key, *, as_stored):
        state = await state_for_key(key, as_stored=as_stored)
        if str(key) == str(other):
            replacement = root / "replacement.md"
            replacement.write_bytes(target.read_bytes())
            replacement.replace(target)
            if not target.samefile(other):
                other.unlink()
                os.link(target, other)
        return state

    monkeypatch.setattr(comp.storage, "get_chunk_index_state", replace_after_read)
    with pytest.raises(RetryableError):
        await comp.index_engine.index_file(target, force=True)
    assert _counts(comp) == {str(target): 2, str(other): 2}


@pytest.mark.asyncio
async def test_refused_mutation_holds_rows_only_under_an_alias(bm25_only_components, monkeypatch):
    monkeypatch.setattr(sqlite_helpers, "FOLDS_UNICODE_FORMS", True)
    comp, root = bm25_only_components
    target = root / "café.md"
    other = Path(unicodedata.normalize("NFD", str(target)))
    await _twinned(comp, target, str(other))
    if not other.exists():
        os.link(target, other)
    await comp.storage.delete_by_source(target, as_stored=True)
    secret = "AKIA" + "IOSFODNN7EXAMPLE"
    target.write_text(f"## Credentials\n\naws key {secret}\n", encoding="utf-8")
    preflight = comp.index_engine.preflight_mutation(
        target, target.read_bytes(), source_path=target
    )
    assert preflight.rejection is not None
    await comp.index_engine.refuse_mutation(target, preflight)
    assert not await comp.storage.bm25_search("heron")


@pytest.mark.asyncio
@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize("surface", ["mcp", "web"])
@pytest.mark.parametrize(
    ("split", "requested"), [(False, "personal"), (True, "work"), (True, None)]
)
async def test_append_checks_legacy_namespaces_before_writing(
    bm25_only_components, surface, split, requested
):
    from memtomem.server.tools.memory_crud import mem_add

    comp, root = bm25_only_components
    comp.config.namespace.default_namespace = "work"
    path = root / "café.md"
    path.write_text(_NOTE, encoding="utf-8")
    assert (await comp.index_engine.index_file(path, namespace="work")).indexed_chunks == 2
    key = sqlite_helpers.norm_path(path)
    legacy = unicodedata.normalize("NFD", key)
    db = comp.storage._get_db()
    if split:
        db.execute(
            "UPDATE chunks SET source_file=?, namespace='personal' WHERE content LIKE '%second%'",
            (legacy,),
        )
    else:
        db.execute("UPDATE chunks SET source_file=?", (legacy,))
    db.commit()
    sql = "SELECT id,source_file,namespace FROM chunks ORDER BY id"
    before = [tuple(row) for row in db.execute(sql)]
    assert {(k, ns) for _, k, ns in before} == (
        {(key, "work"), (legacy, "personal")} if split else {(legacy, "work")}
    )
    original = path.read_bytes()
    if surface == "mcp":
        ctx = StubCtx(AppContext.from_components(comp))
        error = await mem_add(content="another entry", file=path.name, namespace=requested, ctx=ctx)
        assert error.startswith("Error:"), error
    else:
        data = {"content": "another entry", "file": path.name}
        if requested is not None:
            data["namespace"] = requested
        async with _web_client(comp) as client:
            response = await client.post("/api/add", json=data)
        assert response.status_code == 409, response.text
        error = response.json()["detail"]
    assert "allow_namespace_mix" in error and "'personal'" in error and "'work'" in error
    assert path.read_bytes() == original
    assert [tuple(row) for row in db.execute(sql)] == before


async def _mixed(comp, root: Path, *, second_key: str, first_key: str = "nfc") -> Path:
    """``café.md`` with a ``work`` and a ``personal`` row, each under the spelling given."""
    comp.config.namespace.default_namespace = "work"
    path = root / "café.md"
    path.write_text(_NOTE, encoding="utf-8")
    assert (await comp.index_engine.index_file(path, namespace="work")).indexed_chunks == 2
    key = sqlite_helpers.norm_path(path)
    keys = {"nfc": key, "nfd": unicodedata.normalize("NFD", key)}
    db = comp.storage._get_db()
    db.execute("UPDATE chunks SET source_file=?", (keys[first_key],))
    db.execute(
        "UPDATE chunks SET source_file=?, namespace='personal' WHERE content LIKE '%second%'",
        (keys[second_key],),
    )
    db.commit()
    return path


def _link_nfd(path: Path) -> tuple[Path, bool]:
    """``path`` under its NFD spelling, and whether a hard link had to be made for it.

    A volume that keeps the two forms apart has no such entry, and a delete
    through the legacy key would then find its source missing.
    """
    nfd = Path(unicodedata.normalize("NFD", str(path)))
    if nfd.exists():
        return nfd, False
    nfd.hardlink_to(path)
    return nfd, True


@pytest.mark.asyncio
@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize("surface", ["mcp", "batch", "cli", "web", "langgraph"])
@pytest.mark.parametrize(
    ("state", "override"),
    [
        ("split", True),
        ("one spelling", True),
        ("empty", True),
        ("empty", False),
        ("missing", True),
        ("missing", False),
    ],
)
async def test_an_append_the_mix_guard_lets_through_is_indexed(
    bm25_only_components, monkeypatch, surface, state, override
):
    """The rebuild of two spellings needs a namespace, so the append names one first.

    An empty or missing file passes the guard without the override and can still
    have rows. A mixed file under one spelling is not rebuilt: its rows stay put.
    """
    if surface == "langgraph" and override:
        pytest.skip("the LangGraph store has no override")
    comp, root = bm25_only_components
    path = await _mixed(comp, root, second_key="nfc" if state == "one spelling" else "nfd")
    if state == "empty":
        path.write_text("", encoding="utf-8")
    elif state == "missing":
        path.unlink()

    entry = "another entry about the osprey"
    if surface == "web":
        async with _web_client(comp) as client:
            response = await client.post(
                "/api/add",
                json={"content": entry, "file": path.name, "allow_namespace_mix": override},
            )
        assert response.status_code == 200, response.text
    elif surface == "cli":
        from contextlib import asynccontextmanager

        from memtomem.cli import _bootstrap
        from memtomem.cli.memory import _add

        @asynccontextmanager
        async def components():
            yield comp

        monkeypatch.setattr(_bootstrap, "cli_components", components)
        await _add(entry, None, [], path.name, allow_namespace_mix=override)
    elif surface == "langgraph":
        from memtomem.integrations.langgraph import MemtomemStore

        store = MemtomemStore()
        store._components = comp
        result = await store.add(entry, file=str(path))
        assert "error" not in result, result
    else:
        from memtomem.server.tools.memory_crud import mem_add, mem_batch_add

        ctx = StubCtx(AppContext.from_components(comp))
        options = {"file": path.name, "allow_namespace_mix": override, "ctx": ctx}
        if surface == "mcp":
            answer = await mem_add(content=entry, **options)
        else:
            answer = await mem_batch_add([{"key": "Osprey", "value": entry}], **options)
        assert not answer.startswith("Error"), answer

    assert path.read_text(encoding="utf-8").count(entry) == 1
    db = comp.storage._get_db()
    rows = db.execute("SELECT source_file, namespace, content FROM chunks").fetchall()
    assert {row[0] for row in rows} == {sqlite_helpers.norm_path(path)}
    assert [row[1] for row in rows if "osprey" in row[2]] == ["work"]
    kept = {row[1] for row in rows if "second" in row[2]}
    assert kept == {"split": {"work"}, "one spelling": {"personal"}}.get(state, set())


@pytest.mark.asyncio
@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize("surface", ["mcp", "web"])
@pytest.mark.parametrize("op", ["edit", "delete"])
async def test_a_rewrite_that_would_rebuild_a_mixed_file_is_refused_first(
    bm25_only_components, monkeypatch, surface, op
):
    comp, root = bm25_only_components
    path = await _mixed(comp, root, first_key="nfd", second_key="nfd")
    _link_nfd(path)
    db = comp.storage._get_db()
    sql = "SELECT id, source_file, namespace, content FROM chunks ORDER BY id"
    before, data = [tuple(row) for row in db.execute(sql)], path.read_bytes()
    chunk_id = next(row[0] for row in before if "second" in row[3])

    async def no_index(*args, **kwargs):
        raise AssertionError("the file was re-indexed")

    monkeypatch.setattr(comp.index_engine, "index_file", no_index)
    if surface == "mcp":
        ctx = StubCtx(AppContext.from_components(comp))
        if op == "edit":
            answer = await mem_edit(chunk_id, "osprey", ctx=ctx)
        else:
            answer = await mem_delete(chunk_id=chunk_id, ctx=ctx)
        assert "nothing was written" in answer and "mm index --force --namespace" in answer
    else:
        async with _web_client(comp) as client:
            if op == "edit":
                response = await client.patch(
                    f"/api/chunks/{chunk_id}", json={"new_content": "osprey"}
                )
            else:
                response = await client.delete(f"/api/chunks/{chunk_id}")
        assert response.status_code == 409, response.text
        answer = response.text
        assert str(root) not in answer
    assert "span several namespaces" in answer
    assert path.read_bytes() == data
    assert [tuple(row) for row in db.execute(sql)] == before


@pytest.mark.asyncio
async def test_web_delete_answers_503_when_the_rewrite_check_cannot_read_the_namespace(
    bm25_only_components, monkeypatch
):
    from memtomem.indexing.engine import NamespaceResolutionError

    comp, root = bm25_only_components
    path = root / "a.md"
    path.write_text(_NOTE, encoding="utf-8")
    await comp.index_engine.index_file(path)
    data, counts = path.read_bytes(), _counts(comp)

    async def unavailable(*args, **kwargs):
        raise NamespaceResolutionError("the store did not answer")

    monkeypatch.setattr(comp.index_engine, "rewrite_refusal", unavailable)
    async with _web_client(comp) as client:
        response = await client.delete(f"/api/chunks/{_chunk_id(comp, str(path))}")
    assert response.status_code == 503, response.text
    assert "nothing was deleted" in response.json()["detail"]
    assert path.read_bytes() == data and _counts(comp) == counts


@pytest.mark.asyncio
@pytest.mark.usefixtures("folds_unicode_forms")
async def test_the_command_in_the_mixed_refusal_makes_the_edit_possible(bm25_only_components):
    comp, root = bm25_only_components
    path = await _mixed(comp, root, first_key="nfd", second_key="nfd")
    quoted, linked = _link_nfd(path)
    rows = await comp.storage.list_chunks_by_source(quoted, as_stored=True)
    chunk = next(row for row in rows if "second" in row.content)
    ctx = StubCtx(AppContext.from_components(comp))
    refusal = await mem_edit(str(chunk.id), "osprey", ctx=ctx)
    assert "mm index --force --namespace <name>" in refusal and str(quoted) in refusal

    await comp.index_engine.index_file(quoted, force=True, namespace="work")
    assert _counts(comp) == {sqlite_helpers.norm_path(path): 2}
    if linked:  # A source with two hard links is refused for another reason.
        quoted.unlink()
    rows = await comp.storage.list_chunks_by_source(path)
    chunk = next(row for row in rows if "second" in row.content)
    answer = await mem_edit(str(chunk.id), "osprey", ctx=ctx)
    assert answer.startswith("Memory updated"), answer
