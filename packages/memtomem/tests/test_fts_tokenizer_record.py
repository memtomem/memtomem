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
from importlib.metadata import PackageNotFoundError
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
_UNKNOWN = "keyword_index_tokenizer_unknown"
_UNI, _KIWI = frozenset({"unicode61"}), frozenset({"kiwipiepy"})


class _FakeKiwi:
    def tokenize(self, text):
        return [SimpleNamespace(form=word) for word in text.split()]


@pytest.fixture(autouse=True)
def kiwi(monkeypatch):
    """Kiwi works, without a version unless one is given; ``kiwi(False)`` fails to import."""

    def _set(works: bool, version: str | None = None) -> None:
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", _FakeKiwi() if works else None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", not works)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_version", version if works else None)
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
        assert await store.keyword_index_tokenizers() == frozenset()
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
        self, open_store, existing, kiwi
    ) -> None:
        """The vectors fail after the keyword rows; the caller commits anyway."""
        kiwi(True, "0.25.1")
        store = await open_store("kiwipiepy")
        note = _chunk("a.md")
        await store.upsert_chunks([note])
        kiwi(True, "0.26.0")
        broken = note if existing else _chunk("b.md")
        broken.embedding = [0.1, 0.2, 0.3]
        async with store.transaction():
            with pytest.raises(StorageError):
                await store.upsert_chunks([broken])
        rows = store._get_db().execute("SELECT count(*) FROM chunks_fts").fetchone()[0]
        assert rows == (1 if existing else 2)
        assert _raw(store) == "kiwipiepy 0.25,kiwipiepy 0.26"

    async def test_a_redone_pass_records_the_tokenizer_that_won(
        self, open_store, monkeypatch, kiwi
    ) -> None:
        kiwi(True, "0.26.0")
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
        assert _raw(store) == "kiwipiepy 0.26"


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


class TestKiwiVersions:
    """Another minor version of kiwipiepy is another tokenizer (#4602)."""

    async def test_both_versions_are_recorded_and_a_rebuild_settles_it(
        self, open_store, kiwi
    ) -> None:
        kiwi(True, "0.25.1")
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        assert _raw(store) == "kiwipiepy 0.25"
        assert _kinds(await _report(store)) == []

        kiwi(True, "0.26.0")
        report = await _report(store)
        (warning,) = [w for w in report["warnings"] if w["kind"] == _KIND]
        assert warning["recorded"] == ["kiwipiepy 0.25"]
        assert "tokenizes with kiwipiepy 0.26, but" in warning["detail"]
        assert report["runtime"]["keyword_tokenizer"] == "kiwipiepy 0.26"
        assert "Keyword search:  kiwipiepy 0.26" in render_status_report(report)

        await store.upsert_chunks([_chunk("b.md")])
        assert _raw(store) == "kiwipiepy 0.25,kiwipiepy 0.26"
        await store.rebuild_fts()
        assert _raw(store) == "kiwipiepy 0.26"
        assert _kinds(await _report(store)) == []

        # The process still on 0.25 now sees it, which is true.
        kiwi(True, "0.25.1")
        assert _kinds(await _report(store)) == [_KIND]

    async def test_two_processes_on_one_store_each_see_the_truth(self, open_store, kiwi) -> None:
        old, new = await open_store("kiwipiepy"), await open_store("kiwipiepy")

        async def _seen() -> list[list[str]]:
            kiwi(True, "0.25.1")
            kinds = [_kinds(await _report(old))]
            kiwi(True, "0.26.0")
            return [*kinds, _kinds(await _report(new))]

        kiwi(True, "0.25.1")
        await old.upsert_chunks([_chunk("a.md")])
        assert await _seen() == [[], [_KIND]]
        await new.upsert_chunks([_chunk("b.md")])
        assert await _seen() == [[_KIND], [_KIND]]
        await new.rebuild_fts()
        assert await _seen() == [[_KIND], []]
        kiwi(True, "0.25.1")
        await old.rebuild_fts()
        assert _raw(old) == "kiwipiepy 0.25"
        assert await _seen() == [[], [_KIND]]

    async def test_a_switch_late_in_the_report_does_not_split_it(
        self, open_store, kiwi, monkeypatch
    ) -> None:
        kiwi(True, "0.26.0")
        monkeypatch.setattr(status_config, "_PREFIX_INDEX_NOTICE_MIN_CHUNKS", 0)
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])

        async def _switched_meanwhile() -> bool:
            store.set_fts_tokenizer("unicode61")
            return False

        monkeypatch.setattr(store, "keyword_index_is_legacy", _switched_meanwhile)
        report = await _report(store, "kiwipiepy")
        assert store.fts_tokenizer == "unicode61"
        assert _kinds(report) == []
        assert report["runtime"]["keyword_tokenizer"] == "kiwipiepy 0.26"

    async def test_an_updated_row_counts_as_written(self, open_store, kiwi) -> None:
        kiwi(True, "0.25.1")
        store = await open_store("kiwipiepy")
        chunk = _chunk("a.md")
        await store.upsert_chunks([chunk])
        kiwi(True, "0.26.0")
        await store.upsert_chunks([chunk])
        assert _raw(store) == "kiwipiepy 0.25,kiwipiepy 0.26"

    async def test_a_patch_version_is_the_same_tokenizer(self, open_store, kiwi) -> None:
        kiwi(True, "0.26.0")
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        kiwi(True, "0.26.4")
        await store.upsert_chunks([_chunk("b.md")])
        assert _raw(store) == "kiwipiepy 0.26"
        assert _kinds(await _report(store)) == []

    @pytest.mark.parametrize(
        ("record", "local", "expected"),
        [
            (None, "0.26.0", [_UNKNOWN]),
            # Without a version nothing would tell the user when it is settled.
            (None, None, []),
            ("kiwipiepy", "0.26.0", []),
            ("kiwipiepy 0.26", None, []),
            ("kiwipiepy,kiwipiepy 0.26", "0.26.0", []),
            ("kiwipiepy,kiwipiepy 0.25", "0.26.0", [_KIND]),
            ("kiwipiepy,unicode61", None, [_KIND]),
            ("kiwipiepy 0.26.1", "0.26.0", []),
        ],
    )
    async def test_what_an_incomplete_record_calls_for(
        self, open_store, kiwi, record, local, expected
    ) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
        if record is not None:
            _sql(store, f"INSERT INTO _memtomem_meta VALUES ('fts_tokenizers', '{record}')")
        kiwi(True, local)
        assert _kinds(await _report(store)) == expected

        await store.rebuild_fts()
        assert _kinds(await _report(store)) == []

    async def test_the_notice_does_not_return_after_a_rebuild_without_a_version(
        self, open_store, kiwi, monkeypatch
    ) -> None:
        """The metadata has a version, the loaded module gives none."""
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
        monkeypatch.setattr(fts_tokenizer, "distribution_version", lambda _name: "0.26.0")

        def _fresh_process() -> None:
            monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)

        _fresh_process()
        assert _kinds(await _report(store)) == [_UNKNOWN]
        kiwi(True)
        await store.rebuild_fts()
        _fresh_process()
        assert _kinds(await _report(store)) == []

    @pytest.mark.parametrize("configured", ["unicode61", "kiwipiepy"])
    async def test_a_unicode61_backend_is_not_asked(self, open_store, kiwi, configured) -> None:
        store = await open_store("unicode61")
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
        kiwi(True, "0.26.0")
        assert _UNKNOWN not in _kinds(await _report(store, configured))

    async def test_a_pending_switch_comes_first(self, open_store, kiwi) -> None:
        store = await open_store("kiwipiepy")
        await store.upsert_chunks([_chunk("a.md")])
        _sql(store, "DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
        kiwi(True, "0.26.0")
        assert _kinds(await _report(store, "unicode61")) == ["tokenizer_switch_pending"]


class TestIdentity:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("0.26.0", "kiwipiepy 0.26"),
            ("1.0rc1", "kiwipiepy 1.0"),
            ("0.26", "kiwipiepy 0.26"),
            ("dev", "kiwipiepy"),
            ("", "kiwipiepy"),
            (None, "kiwipiepy"),
            ((0, 26, 0), "kiwipiepy"),
        ],
    )
    def test_the_loaded_version_wins_over_the_installed_one(
        self, kiwi, monkeypatch, version, expected
    ) -> None:
        monkeypatch.setattr(fts_tokenizer, "distribution_version", lambda _name: "9.9.9")
        kiwi(True, version)
        assert fts_tokenizer.tokenizer_identity("kiwipiepy") == expected
        assert fts_tokenizer.tokenizer_identity("unicode61") == "unicode61"

    def test_before_loading_it_is_the_installed_version(self, monkeypatch) -> None:
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "distribution_version", lambda _name: "0.26.0")
        assert fts_tokenizer.tokenizer_identity("kiwipiepy") == "kiwipiepy 0.26"
        assert fts_tokenizer._kiwi_instance is None

    def test_a_package_without_metadata_has_no_version(self, monkeypatch) -> None:
        def _missing(name: str) -> str:
            raise PackageNotFoundError(name)

        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "distribution_version", _missing)
        assert fts_tokenizer.tokenizer_identity("kiwipiepy") == "kiwipiepy"

    def test_the_loader_keeps_the_version_of_the_module_it_loaded(self, monkeypatch) -> None:
        module = SimpleNamespace(Kiwi=_FakeKiwi, __version__="0.26.3")
        monkeypatch.setitem(sys.modules, "kiwipiepy", module)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        assert fts_tokenizer.usable_tokenizer("kiwipiepy") == "kiwipiepy"
        module.__version__ = "0.27.0"
        assert fts_tokenizer.tokenizer_identity("kiwipiepy") == "kiwipiepy 0.26"

    def test_the_version_is_known_before_the_instance_is_shared(self, monkeypatch) -> None:
        """Another thread that saw the instance first would record no version."""
        shared_before_version = []

        class _Module:
            Kiwi = _FakeKiwi

            @property
            def __version__(self) -> str:
                shared_before_version.append(fts_tokenizer._kiwi_instance is not None)
                return "0.26.3"

        monkeypatch.setitem(sys.modules, "kiwipiepy", _Module())
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        assert fts_tokenizer.usable_tokenizer("kiwipiepy") == "kiwipiepy"
        assert shared_before_version == [False]
        assert fts_tokenizer.tokenizer_identity("kiwipiepy") == "kiwipiepy 0.26"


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
