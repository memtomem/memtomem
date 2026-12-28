"""The store records which tokenizers wrote its keyword index (#3404).

Two backends on one file with different tokenizers put two kinds of rows into
``chunks_fts``. The writer that mixes the index records it, so every process
sees the mismatch in its status, the correctly configured one included.

Kiwi is a stand-in here: the record depends on which tokenizer ran, not on what
it produced.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from memtomem.config import Mem2MemConfig, StorageConfig
from memtomem.errors import StorageError
from memtomem.models import Chunk, ChunkMetadata
from memtomem.server.context import AppContext
from memtomem.server.tools import status_config
from memtomem.server.tools.status_config import collect_status_report, render_status_report
from memtomem.storage import fts_tokenizer, sqlite_backend
from memtomem.storage.sqlite_backend import SqliteBackend

_KIND = "keyword_index_tokenizer_mismatch"
_UNI, _KIWI = frozenset({"unicode61"}), frozenset({"kiwipiepy"})


class _FakeKiwi:
    def tokenize(self, text):
        return [SimpleNamespace(form=word) for word in text.split()]


@pytest.fixture(autouse=True)
def kiwi(monkeypatch):
    """Kiwi works; ``kiwi(False)`` makes it fail to import, as the loader records it."""

    def _set(works: bool) -> None:
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", _FakeKiwi() if works else None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", not works)
        _installed(works)

    def _installed(found: bool) -> None:
        monkeypatch.setattr(
            status_config,
            "_dependency_state",
            lambda module, distribution=None: {"available": found, "version": None},
        )

    _set(True)
    return _set


@pytest.fixture
async def open_store(tmp_path):
    opened = []

    async def _open(tokenizer: str = "unicode61") -> SqliteBackend:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "s.db"), dimension=2, fts_tokenizer=tokenizer
        )
        await backend.initialize()
        opened.append(backend)
        return backend

    yield _open
    for backend in opened:
        await backend.close()


def _chunk(name: str, text: str = "the harbour note", namespace: str = "default") -> Chunk:
    return Chunk(
        content=text,
        metadata=ChunkMetadata(source_file=Path("/notes") / name, namespace=namespace),
        embedding=[0.1, 0.2],
    )


def _sql(store: SqliteBackend, *statements: str) -> None:
    db = sqlite3.connect(store._config.sqlite_path, timeout=10)
    try:
        for statement in statements:
            db.execute(statement)
        db.commit()
    finally:
        db.close()


def _raw(store: SqliteBackend) -> str | None:
    db = sqlite3.connect(store._config.sqlite_path, timeout=10)
    try:
        row = db.execute("SELECT value FROM _memtomem_meta WHERE key='fts_tokenizers'").fetchone()
    finally:
        db.close()
    return row[0] if row else None


async def _report(store: SqliteBackend, configured: str | None = None) -> dict:
    comp = SimpleNamespace(
        config=Mem2MemConfig(search={"tokenizer": configured or store.fts_tokenizer}),
        storage=store,
        embedder=SimpleNamespace(),
    )
    return await collect_status_report(AppContext.from_components(comp))


def _kinds(report: dict) -> list[str]:
    return [
        w["kind"]
        for w in report["warnings"]
        if w["kind"].startswith(("tokenizer_", "keyword_index_"))
    ]


class TestTwoProcesses:
    async def test_the_healthy_process_sees_the_mix_and_a_rebuild_clears_it(
        self, open_store
    ) -> None:
        korean, other = await open_store("kiwipiepy"), await open_store("unicode61")
        await korean.upsert_chunks([_chunk("a.md")])
        assert _kinds(await _report(korean)) == []
        await korean.rebuild_fts()

        await other.upsert_chunks([_chunk("b.md")])

        assert await korean.keyword_index_tokenizers() == _UNI | _KIWI
        assert _kinds(await _report(korean)) == [_KIND]
        assert _kinds(await _report(other)) == [_KIND]

        await korean.rebuild_fts()
        assert await other.keyword_index_tokenizers() == _KIWI
        assert _kinds(await _report(korean)) == []
        assert _kinds(await _report(other)) == [_KIND]

    async def test_an_upsert_that_waited_behind_a_switch_is_recorded(
        self, open_store, monkeypatch
    ) -> None:
        """It took the old tokenizer at its start and writes it over the new index."""
        store = await open_store("unicode61")
        await store.upsert_chunks([_chunk("a.md")])
        peer = await open_store("kiwipiepy")
        # The switch lands between the call's start and its first write.
        real = store._get_db

        def _switched():
            monkeypatch.setattr(store, "_get_db", real)
            store._fts_tokenizer = "kiwipiepy"
            return real()

        await peer.rebuild_fts()
        monkeypatch.setattr(store, "_get_db", _switched)
        await store.upsert_chunks([_chunk("b.md")])
        assert store.fts_tokenizer == "kiwipiepy"
        assert await store.keyword_index_tokenizers() == _UNI | _KIWI


class TestUnknown:
    async def test_a_store_with_rows_from_before_the_record_stays_unknown(self, open_store) -> None:
        store = await open_store()
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")

        await store.upsert_chunks([_chunk("b.md")])
        assert _raw(store) is None
        assert await store.keyword_index_tokenizers() is None
        store.set_fts_tokenizer("kiwipiepy")
        assert _kinds(await _report(store)) == []

        await store.rebuild_fts()
        assert await store.keyword_index_tokenizers() == _KIWI

    @pytest.mark.parametrize("value", ["", "unicode61,", "mecab", "unicode61,mecab", "UNICODE61"])
    async def test_an_unrecognised_value_is_unknown_and_left_alone(self, open_store, value) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, f"UPDATE _memtomem_meta SET value='{value}' WHERE key='fts_tokenizers'")

        assert await store.keyword_index_tokenizers() is None
        assert _kinds(await _report(store)) == []
        await store.upsert_chunks([_chunk("b.md")])
        assert _raw(store) == value


class TestAnEmptiedIndexStartsAgain:
    @pytest.mark.parametrize("how", ["chunks", "source", "namespace", "reset"])
    async def test_after_each_deletion(self, open_store, how) -> None:
        store = await open_store("kiwipiepy")
        old = _chunk("a.md", namespace="old")
        await store.upsert_chunks([old])
        if how == "chunks":
            await store.delete_chunks([old.id])
        elif how == "source":
            await store.delete_by_source(old.metadata.source_file)
        elif how == "namespace":
            await store.delete_by_namespace("old")
        else:
            await store.reset_all()
        # An empty index is unknown, whatever the row still says.
        assert await store.keyword_index_tokenizers() is None

        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([_chunk("b.md")])
        assert await store.keyword_index_tokenizers() == _UNI

    async def test_delete_and_refill_in_one_transaction(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        old = _chunk("a.md")
        await store.upsert_chunks([old])
        store.set_fts_tokenizer("unicode61")
        async with store.transaction():
            await store.delete_chunks([old.id])
            await store.upsert_chunks([_chunk("b.md")])
            await store.upsert_chunks([_chunk("c.md")])
        assert await store.keyword_index_tokenizers() == _UNI

    @pytest.mark.parametrize("recorded", [True, False])
    async def test_an_orphan_row_the_insert_replaces_does_not_count(
        self, open_store, recorded
    ) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        # The chunk goes, its keyword row stays, and its rowid is used again.
        _sql(store, "DELETE FROM chunks")
        if not recorded:
            _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([_chunk("b.md")])
        db = store._get_db()
        assert db.execute("SELECT count(*) FROM chunks_fts").fetchone()[0] == 1
        assert await store.keyword_index_tokenizers() == _UNI


class TestOnlyWrittenRowsCount:
    async def test_an_insert_that_lost_the_race_records_nothing(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([_chunk("a.md")])  # same row under another id
        assert await store.keyword_index_tokenizers() == _KIWI

    async def test_an_ignored_insert_does_not_load_kiwi(self, open_store, monkeypatch) -> None:
        """Loading it can turn the whole process to the fallback."""
        store = await open_store("unicode61")
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("kiwipiepy")
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setitem(sys.modules, "kiwipiepy", None)
        await store.upsert_chunks([_chunk("a.md")])
        assert store.fts_tokenizer_effective == "kiwipiepy"

    async def test_an_update_without_a_keyword_row_records_nothing(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        lost = _chunk("a.md")
        await store.upsert_chunks([lost, _chunk("b.md")])
        _sql(
            store,
            "DELETE FROM chunks_fts WHERE rowid = "
            f"(SELECT rowid FROM chunks WHERE id = '{lost.id}')",
        )
        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([lost])
        assert await store.keyword_index_tokenizers() == _KIWI

    async def test_an_update_of_a_keyword_row_is_recorded(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        note = _chunk("a.md")
        await store.upsert_chunks([note])
        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([note])
        assert await store.keyword_index_tokenizers() == _UNI | _KIWI

    async def test_a_rebuild_without_rows_forgets_the_record(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        note = _chunk("a.md")
        await store.upsert_chunks([note])
        await store.delete_chunks([note.id])
        assert await store.rebuild_fts() == 0
        assert _raw(store) is None


class TestTheRecordSharesTheTransaction:
    async def test_a_rolled_back_transaction_leaves_it(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("unicode61")
        with pytest.raises(RuntimeError, match="stop"):
            async with store.transaction():
                await store.upsert_chunks([_chunk("b.md")])
                raise RuntimeError("stop")
        assert await store.keyword_index_tokenizers() == _KIWI

    async def test_a_failed_rebuild_leaves_it(self, open_store, monkeypatch) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])

        # Told apart from what a rebuild writes, whichever tokenizer it uses.
        _sql(store, "UPDATE chunks_fts SET content='as it was'")
        real = sqlite_backend.replace_fts_tokenizers

        def _fail_after_writing(conn, tokenizer):
            real(conn, tokenizer)
            raise RuntimeError("disk full")

        monkeypatch.setattr(sqlite_backend, "replace_fts_tokenizers", _fail_after_writing)
        with pytest.raises(RuntimeError, match="disk full"):
            await store.rebuild_fts(tokenizer="unicode61")
        assert await store.keyword_index_tokenizers() == _KIWI
        rows = store._get_db().execute("SELECT content FROM chunks_fts").fetchall()
        assert [row[0] for row in rows] == ["as it was"]

    @pytest.mark.parametrize("existing", [True, False], ids=["update", "insert"])
    async def test_rows_kept_after_a_caught_failure_are_recorded(
        self, open_store, existing
    ) -> None:
        """The vectors fail after the keyword rows; the caller commits anyway."""
        store = await open_store("kiwipiepy")
        note = _chunk("a.md")
        await store.upsert_chunks([note])
        store.set_fts_tokenizer("unicode61")
        broken = note if existing else _chunk("b.md")
        broken.embedding = [0.1, 0.2, 0.3]
        async with store.transaction():
            with pytest.raises(StorageError):
                await store.upsert_chunks([broken])
        rows = store._get_db().execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
        assert rows == (1 if existing else 2)
        assert await store.keyword_index_tokenizers() == _UNI | _KIWI

    async def test_a_redone_pass_records_the_tokenizer_that_won(
        self, open_store, monkeypatch
    ) -> None:
        store = await open_store("unicode61")
        await store.upsert_chunks([_chunk("a.md")])
        real, used = fts_tokenizer.tokenize_for_fts, []

        def _switching(text, **kwargs):
            used.append(kwargs["tokenizer"])
            store.set_fts_tokenizer("kiwipiepy")
            return real(text, **kwargs)

        monkeypatch.setattr(fts_tokenizer, "tokenize_for_fts", _switching)
        await store.rebuild_fts()
        assert used == ["unicode61", "kiwipiepy"]
        assert await store.keyword_index_tokenizers() == _KIWI


class TestWithoutKiwi:
    @pytest.mark.parametrize("text", ["the harbour note", ""], ids=["text", "empty-text"])
    async def test_the_tokenizer_that_ran_is_recorded(self, open_store, monkeypatch, text) -> None:
        """Settled by loading Kiwi, so an empty text cannot claim kiwipiepy."""
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        monkeypatch.setitem(sys.modules, "kiwipiepy", None)
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md", text)])
        assert await store.keyword_index_tokenizers() == _UNI

        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        _sql(store, "UPDATE _memtomem_meta SET value='kiwipiepy' WHERE key='fts_tokenizers'")
        await store.rebuild_fts()
        assert await store.keyword_index_tokenizers() == _UNI


class TestTheWarning:
    @pytest.mark.parametrize(
        ("configured", "live", "works", "writers", "expected"),
        [
            ("unicode61", "unicode61", True, _UNI, []),
            ("unicode61", "unicode61", True, _KIWI, [_KIND]),
            ("unicode61", "unicode61", True, _UNI | _KIWI, [_KIND]),
            # Its fix already covers every process and ends in a rebuild.
            ("kiwipiepy", "kiwipiepy", False, _UNI | _KIWI, ["tokenizer_fallback"]),
            # That fix is about this server only.
            ("kiwipiepy", "unicode61", True, _UNI, ["tokenizer_switch_pending"]),
            ("kiwipiepy", "unicode61", True, _KIWI, ["tokenizer_switch_pending", _KIND]),
            ("kiwipiepy", "unicode61", True, _UNI | _KIWI, ["tokenizer_switch_pending", _KIND]),
            # A kiwipiepy backend without the module tokenizes as unicode61.
            ("unicode61", "kiwipiepy", False, _UNI, ["tokenizer_switch_pending"]),
            ("unicode61", "kiwipiepy", False, _KIWI, ["tokenizer_switch_pending", _KIND]),
        ],
    )
    async def test_beside_the_other_tokenizer_warnings(
        self, open_store, monkeypatch, kiwi, configured, live, works, writers, expected
    ) -> None:
        # Any store is large enough, so a missing prefix notice is a decision.
        monkeypatch.setattr(status_config, "_PREFIX_INDEX_NOTICE_MIN_CHUNKS", 0)
        store = await open_store()
        for name in sorted(writers):
            store.set_fts_tokenizer(name)
            await store.upsert_chunks([_chunk(f"{name}.md")])
        assert await store.keyword_index_tokenizers() == writers
        monkeypatch.setattr(store, "keyword_index_is_legacy", AsyncMock(return_value=True))
        store.set_fts_tokenizer(live)
        kiwi(works)

        kinds = _kinds(await _report(store, configured))
        assert kinds == (expected or ["keyword_index_no_prefix_index"])

    async def test_a_module_not_found_yet_counts_as_the_fallback(
        self, open_store, monkeypatch
    ) -> None:
        """Before the first keyword call nothing has tripped the fallback."""
        store = await open_store()
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("kiwipiepy")
        monkeypatch.setattr(
            status_config, "_dependency_state", lambda *a, **k: {"available": False}
        )
        assert store.fts_tokenizer_effective == "kiwipiepy"
        assert _kinds(await _report(store, "unicode61")) == ["tokenizer_switch_pending"]

    async def test_its_fields_reach_both_renderings(self, open_store) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("unicode61")
        await store.upsert_chunks([_chunk("b.md")])

        report = await _report(store)
        (warning,) = [w for w in report["warnings"] if w["kind"] == _KIND]
        assert json.loads(json.dumps(warning)) == warning
        assert (warning["configured"], warning["active"]) == ("unicode61", "unicode61")
        assert warning["recorded"] == ["kiwipiepy", "unicode61"]
        assert "tokenizes with unicode61" in warning["detail"]
        assert "written with kiwipiepy and unicode61" in warning["detail"]
        text = render_status_report(report)
        for part in (_KIND, warning["detail"], warning["fix"], warning["doc"]):
            assert part in text

    async def test_a_switch_during_the_read_leaves_one_consistent_report(
        self, open_store, monkeypatch
    ) -> None:
        store = await open_store("unicode61")
        await store.upsert_chunks([_chunk("a.md")])
        store.set_fts_tokenizer("kiwipiepy")
        real = store.keyword_index_tokenizers

        async def _switched_meanwhile():
            recorded = await real()
            store.set_fts_tokenizer("unicode61")
            return recorded

        monkeypatch.setattr(store, "keyword_index_tokenizers", _switched_meanwhile)
        assert _kinds(await _report(store, "unicode61")) == []

    async def test_a_failed_read_reports_nothing(self, open_store, monkeypatch) -> None:
        store = await open_store()
        await store.upsert_chunks([_chunk("a.md")])
        failing = AsyncMock(side_effect=sqlite3.OperationalError("disk I/O error"))
        monkeypatch.setattr(store, "keyword_index_tokenizers", failing)
        assert _kinds(await _report(store)) == []
        failing.assert_awaited_once()


async def test_a_writer_that_waited_for_the_lock_sees_the_other_writers_rows(
    open_store, tmp_path
) -> None:
    """The emptiness check belongs under the write lock.

    The second writer reaches its first write while the first one's rows are
    uncommitted. Looked at before that point, the index is still empty.
    """
    korean = await open_store("kiwipiepy")
    ready, go, at_the_lock = threading.Event(), threading.Event(), threading.Event()

    async def _second_writer() -> None:
        backend = SqliteBackend(
            StorageConfig(sqlite_path=tmp_path / "s.db"), dimension=2, fts_tokenizer="unicode61"
        )
        await backend.initialize()
        try:
            ready.set()
            assert go.wait(30)
            backend._get_db().set_trace_callback(
                lambda sql: at_the_lock.set() if "INTO chunks (" in " ".join(sql.split()) else None
            )
            await backend.upsert_chunks([_chunk("b.md")])
        finally:
            await backend.close()

    second = asyncio.create_task(asyncio.to_thread(asyncio.run, _second_writer()))
    try:
        assert await asyncio.to_thread(ready.wait, 30)
        async with korean.transaction():
            await korean.upsert_chunks([_chunk("a.md")])
            go.set()
            assert await asyncio.to_thread(at_the_lock.wait, 30)
    finally:
        go.set()
        await second
    db = korean._get_db()
    assert db.execute("SELECT count(*) FROM chunks_fts").fetchone()[0] == 2
    assert await korean.keyword_index_tokenizers() == _UNI | _KIWI
