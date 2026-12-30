"""Status says when a large store's keyword index has no prefix index (#4428).

A store created before the prefix index keeps its ``chunks_fts`` table until
the keyword index is rebuilt. ``mem_status`` and ``mm status`` report
``keyword_index_no_prefix_index`` for such a store once it is large enough,
and not while the same report carries a tokenizer warning, whose remedy
rebuilds the index anyway.

The legacy table is made with the statement stores were created with, over
two indented lines as it was written: that is the text SQLite stored, and the
detector has to recognise it.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from memtomem.config import Mem2MemConfig, StorageConfig
from memtomem.models import Chunk, ChunkMetadata
from memtomem.server.context import AppContext
from memtomem.server.tools import status_config
from memtomem.server.tools.status_config import collect_status_report, render_status_report
from memtomem.storage import fts_tokenizer
from memtomem.storage.sqlite_backend import SqliteBackend

# Written out, not read from the production constants.
_HISTORICAL_STATEMENT = """
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(content, source_file, tokenize='unicode61')
    """
_KIND = "keyword_index_no_prefix_index"
_CHUNKS = 5


def _replace_table(path: Path, statement: str | None) -> None:
    """Give the store the ``chunks_fts`` *statement* creates, or none at all."""
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        rows = db.execute("SELECT rowid, content, source_file FROM chunks_fts").fetchall()
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE chunks_fts")
        if statement is not None:
            db.execute(statement)
            db.executemany(
                "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)", rows
            )
        db.execute("COMMIT")
    finally:
        db.close()


def _make_legacy(store: SqliteBackend) -> None:
    """The earlier table, and no tokenizer record: such a store predates that too (#3404)."""
    path = Path(store._config.sqlite_path)
    _replace_table(path, _HISTORICAL_STATEMENT)
    with sqlite3.connect(path, timeout=10) as db:
        db.execute("DELETE FROM _memtomem_meta WHERE key = 'fts_tokenizers'")
    db.close()


@pytest.fixture
async def store(tmp_path):
    backend = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "notice.db"), dimension=2)
    await backend.initialize()
    await backend.upsert_chunks(
        [
            Chunk(
                content=f"note number {i} about the harbour",
                # Two files for five chunks: the notice counts chunks, not sources.
                metadata=ChunkMetadata(
                    source_file=tmp_path / "notes" / f"n{i % 2}.md",
                    start_line=10 * i + 1,
                    end_line=10 * i + 5,
                ),
                embedding=[0.1, 0.2],
            )
            for i in range(_CHUNKS)
        ]
    )
    try:
        yield backend
    finally:
        await backend.close()


@pytest.fixture
def threshold(monkeypatch):
    def _set(value: int) -> None:
        monkeypatch.setattr(status_config, "_PREFIX_INDEX_NOTICE_MIN_CHUNKS", value)

    _set(_CHUNKS)
    return _set


@pytest.fixture
def probe(monkeypatch, store):
    """The backend's own probe, with its awaits counted."""
    spy = AsyncMock(wraps=store.keyword_index_is_legacy)
    monkeypatch.setattr(store, "keyword_index_is_legacy", spy)
    return spy


async def _report(store, tokenizer: str = "unicode61") -> dict:
    comp = SimpleNamespace(
        config=Mem2MemConfig(search={"tokenizer": tokenizer}),
        storage=store,
        embedder=SimpleNamespace(),
    )
    return await collect_status_report(AppContext.from_components(comp))


def _notices(report: dict) -> list[dict]:
    return [w for w in report["warnings"] if w["kind"] == _KIND]


def _kinds(report: dict) -> list[str]:
    return [w["kind"] for w in report["warnings"]]


class TestTheProbe:
    async def test_a_store_created_now_is_not_legacy(self, store) -> None:
        assert await store.keyword_index_is_legacy() is False

    async def test_the_table_of_an_earlier_store_is_recognised(self, store) -> None:
        _make_legacy(store)
        stored = (
            store._get_db()
            .execute("SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'")
            .fetchone()[0]
        )
        assert "\n" in stored, "the fixture no longer stores the statement over two lines"
        assert await store.keyword_index_is_legacy() is True

    async def test_a_rebuild_ends_it_on_the_same_open_backend(self, store) -> None:
        _make_legacy(store)
        assert await store.keyword_index_is_legacy() is True
        await store.rebuild_fts()
        assert await store.keyword_index_is_legacy() is False

    @pytest.mark.parametrize(
        "statement",
        [
            "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file)",
            "CREATE VIRTUAL TABLE chunks_fts "
            "USING fts5(content, source_file, tokenize='unicode61', prefix='2')",
            "CREATE VIRTUAL TABLE chunks_fts "
            "USING fts5(content, source_file, tokenize='porter unicode61')",
            None,
        ],
        ids=["no-options", "another-prefix", "another-tokenizer", "no-table"],
    )
    async def test_any_other_table_is_not_taken_for_it(self, store, statement) -> None:
        _replace_table(Path(store._config.sqlite_path), statement)
        assert await store.keyword_index_is_legacy() is False


class TestTheNotice:
    async def test_a_legacy_store_at_the_threshold_is_told(self, store, threshold) -> None:
        _make_legacy(store)

        report = await _report(store)

        assert _notices(report) == [
            {
                "kind": "keyword_index_no_prefix_index",
                "chunks": 5,
                "detail": "This store's keyword index has no prefix index. Search still "
                "works, but keyword matching can be slower, especially for long queries.",
                "fix": "rebuild the keyword index once, following the steps in the guide: "
                "before rebuilding, check the store and the intended tokenizer, and "
                "afterwards the tokenizer the rebuild reports. The rebuild holds the "
                "store's write lock while it runs",
                "doc": "docs/guides/configuration.md#prefix-index-of-the-keyword-table",
            }
        ]
        assert type(_notices(report)[0]["chunks"]) is int
        assert await store.get_stats() == {"total_chunks": 5, "total_sources": 2}

    async def test_a_legacy_store_above_the_threshold_is_told(self, store, threshold) -> None:
        _make_legacy(store)
        threshold(_CHUNKS - 1)
        (notice,) = _notices(await _report(store))
        assert notice["chunks"] == _CHUNKS

    async def test_a_legacy_store_below_the_threshold_is_not(self, store, threshold, probe) -> None:
        _make_legacy(store)
        threshold(_CHUNKS + 1)
        assert _notices(await _report(store)) == []
        probe.assert_not_awaited()

    async def test_a_store_with_the_prefix_index_is_not(self, store, threshold, probe) -> None:
        threshold(1)
        assert _notices(await _report(store)) == []
        probe.assert_awaited_once()

    async def test_the_notice_goes_once_the_index_is_rebuilt(self, store, threshold) -> None:
        _make_legacy(store)
        assert len(_notices(await _report(store))) == 1
        await store.rebuild_fts()
        assert _notices(await _report(store)) == []

    def test_the_shipped_threshold(self) -> None:
        # ``threshold`` is not requested here: this reads the real value.
        assert status_config._PREFIX_INDEX_NOTICE_MIN_CHUNKS == 10_000

    async def test_the_text_report_shows_it(self, store, threshold) -> None:
        _make_legacy(store)
        text = render_status_report(await _report(store))
        flat = " ".join(text.split())
        for expected in (
            "- kind: keyword_index_no_prefix_index",
            "This store's keyword index has no prefix index.",
            "rebuild the keyword index once, following the steps in the guide",
            "check the store and the intended tokenizer",
            "holds the store's write lock",
            "docs/guides/configuration.md#prefix-index-of-the-keyword-table",
        ):
            assert expected in flat


class TestBesideATokenizerWarning:
    """Both tokenizer remedies rebuild the index, so the notice waits for them."""

    @pytest.fixture(autouse=True)
    def _clean_tokenizer_state(self, monkeypatch):
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        yield
        monkeypatch.delitem(sys.modules, "kiwipiepy", raising=False)

    @staticmethod
    def _installed(monkeypatch, available: bool) -> None:
        monkeypatch.setattr(
            status_config,
            "_dependency_state",
            lambda module, distribution=None: {"available": available, "version": None},
        )

    @pytest.mark.parametrize(
        ("configured", "live", "installed", "tripped", "expected"),
        [
            ("kiwipiepy", "kiwipiepy", False, False, "tokenizer_fallback"),
            ("kiwipiepy", "kiwipiepy", True, True, "tokenizer_fallback"),
            ("kiwipiepy", "unicode61", True, False, "tokenizer_switch_pending"),
            ("unicode61", "kiwipiepy", True, False, "tokenizer_switch_pending"),
            ("unicode61", "kiwipiepy", False, False, "tokenizer_switch_pending"),
            ("unicode61", "kiwipiepy", True, True, "tokenizer_switch_pending"),
        ],
        ids=[
            "fallback-pending",
            "fallback-tripped",
            "switch-to-kiwi",
            "switch-from-kiwi",
            "switch-with-fallback-pending",
            "switch-with-fallback-tripped",
        ],
    )
    async def test_the_tokenizer_warning_is_shown_alone(
        self, monkeypatch, store, threshold, probe, configured, live, installed, tripped, expected
    ) -> None:
        _make_legacy(store)
        self._installed(monkeypatch, installed)
        store.set_fts_tokenizer(live)
        if tripped:
            # What the first kiwipiepy call leaves behind in a process without the extra.
            monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", True)
            assert (store.fts_tokenizer, store.fts_tokenizer_effective) == (
                "kiwipiepy",
                "unicode61",
            )

        report = await _report(store, configured)

        (tokenizer_warning,) = [w for w in report["warnings"] if w["kind"].startswith("tokenizer_")]
        assert tokenizer_warning["kind"] == expected
        if tripped:
            assert tokenizer_warning["active"] == "unicode61"
        assert _KIND not in _kinds(report)
        probe.assert_not_awaited()

    async def test_a_working_kiwipiepy_store_is_told(
        self, monkeypatch, store, threshold, probe
    ) -> None:
        """This process cannot tell its own version, so nothing is said about that."""
        monkeypatch.setattr(status_config, "tokenizer_identity", lambda name: name)
        _make_legacy(store)
        self._installed(monkeypatch, True)
        store.set_fts_tokenizer("kiwipiepy")
        assert store.fts_tokenizer_effective == "kiwipiepy"

        report = await _report(store, "kiwipiepy")

        assert not [k for k in _kinds(report) if k.startswith("tokenizer_")]
        assert len(_notices(report)) == 1
        probe.assert_awaited_once()

    async def test_it_shows_once_the_tokenizer_warning_clears_without_a_rebuild(
        self, monkeypatch, store, threshold
    ) -> None:
        monkeypatch.setattr(status_config, "tokenizer_identity", lambda name: name)
        _make_legacy(store)
        store.set_fts_tokenizer("kiwipiepy")
        self._installed(monkeypatch, False)
        assert _notices(await _report(store, "kiwipiepy")) == []

        self._installed(monkeypatch, True)

        assert len(_notices(await _report(store, "kiwipiepy"))) == 1

    async def test_an_unknown_kiwipiepy_version_is_told_instead(
        self, monkeypatch, store, threshold, probe
    ) -> None:
        """One rebuild settles both (#4602)."""
        monkeypatch.setattr(status_config, "tokenizer_identity", lambda name: f"{name} 0.26")
        _make_legacy(store)
        self._installed(monkeypatch, True)
        store.set_fts_tokenizer("kiwipiepy")

        report = await _report(store, "kiwipiepy")

        assert "keyword_index_tokenizer_unknown" in _kinds(report)
        assert _notices(report) == []
        probe.assert_not_awaited()


class TestAFailedProbe:
    async def test_the_report_is_produced_without_the_notice(
        self, monkeypatch, store, threshold
    ) -> None:
        _make_legacy(store)
        failing = AsyncMock(side_effect=sqlite3.OperationalError("disk I/O error"))
        monkeypatch.setattr(store, "keyword_index_is_legacy", failing)
        # Another advisory of the same report, to see that it is kept.
        comp = SimpleNamespace(
            config=Mem2MemConfig(search={"enable_dense": False}, mmr={"enabled": True}),
            storage=store,
            embedder=SimpleNamespace(),
        )

        report = await collect_status_report(AppContext.from_components(comp))

        failing.assert_awaited_once()
        assert _notices(report) == []
        assert "mmr_disabled_no_dense" in _kinds(report)

    async def test_a_backend_without_the_probe_gets_no_notice(self, store, threshold) -> None:
        _make_legacy(store)
        assert len(_notices(await _report(store))) == 1  # eligible with the probe

        class _NoProbe:
            def __getattr__(self, name: str):
                if name == "keyword_index_is_legacy":
                    raise AttributeError(name)
                return getattr(store, name)

        assert _notices(await _report(_NoProbe())) == []
