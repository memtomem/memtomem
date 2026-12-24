"""``chunks_fts`` carries a prefix index, and ``rebuild_fts`` gives one to an older store (#3331).

Every plain query word is a prefix term, so without the index FTS5 merges the
doclists of all terms under each prefix on every statement. A new store is
created with ``prefix='1 2 3'``. FTS5 options cannot be altered in place, so a
store created before that keeps its table until ``rebuild_fts`` runs, which
drops the table and creates it again inside the transaction that refills it.

Two kinds of test are here. The structural ones fail when the production line
they name is reverted: the option on a new store, the table replaced by a
rebuild, the transaction around the replacement, the schema check under the
write lock. The compatibility ones pin
that the option changes no result and that a live backend's connections keep
working across the replacement; they hold with or without the option.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path

import pytest

from memtomem.config import StorageConfig
from memtomem.errors import SchemaDowngradeError
from memtomem.models import Chunk, ChunkMetadata
from memtomem.storage import fts_tokenizer
from memtomem.storage import sqlite_backend as sqlite_backend_mod
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_schema import SCHEMA_VERSION

# Written out here, not read from the production constants: a test that
# compared a table with the constant that made it would pass with the option
# removed from both.
_LEGACY_DDL = (
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, tokenize='unicode61')"
)
_PREFIX_OPTION = "prefix='1 2 3'"

_NOTES = {
    "octopus.md": "An octopus has three hearts and a well-known habit of escaping tanks.",
    "ocean.md": "The ocean covers most of the planet; octopuses live in it AND so do crabs.",
    "budget.md": "분기 예산 회의에서 예산 삭감을 논의했다.",
    "atlas.md": "A map of an island, an atoll and a bay.",
    "zebra-crossing.md": "Nothing in this note names its own file.",
}


def _chunk(source: Path, content: str) -> Chunk:
    return Chunk(content=content, metadata=ChunkMetadata(source_file=source), embedding=[0.1, 0.2])


def _ddl(db: sqlite3.Connection) -> str:
    return db.execute("SELECT sql FROM sqlite_master WHERE name = 'chunks_fts'").fetchone()[0]


def _fts_rows(db: sqlite3.Connection) -> list[tuple[int, str, str]]:
    return db.execute(
        "SELECT rowid, content, source_file FROM chunks_fts ORDER BY rowid"
    ).fetchall()


def _integrity_ok(path: Path) -> None:
    db = sqlite3.connect(path)
    try:
        db.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('integrity-check')")
        db.rollback()
    finally:
        db.close()


def _make_legacy(path: Path, *, orphan: bool = False, stale: bool = False) -> None:
    """Replace the table with one created the way stores were before the index.

    The rows are carried over, so the table holds what it held. With *orphan*,
    one more row that no chunk owns; with *stale*, the first chunk's row holds
    text and a source name its chunk does not have. A rebuild writes neither.
    """
    db = sqlite3.connect(path)
    try:
        rows = _fts_rows(db)
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE chunks_fts")
        db.execute(_LEGACY_DDL)
        db.executemany("INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)", rows)
        if stale:
            db.execute(
                "UPDATE chunks_fts SET content = ?, source_file = ? WHERE rowid = ?",
                ("stale words from an older writer", "stale", rows[0][0]),
            )
        if orphan:
            db.execute(
                "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)",
                (987654, "an orphan row left by an older writer", "orphan"),
            )
        db.execute("COMMIT")
        assert "prefix" not in _ddl(db)
    finally:
        db.close()


@pytest.fixture
async def store(tmp_path):
    backend = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "fts.db"), dimension=2)
    await backend.initialize()
    await backend.upsert_chunks(
        [_chunk(tmp_path / "plane-notes" / name, text) for name, text in _NOTES.items()]
    )
    try:
        yield backend
    finally:
        await backend.close()


def _path(store: SqliteBackend) -> Path:
    return Path(store._config.sqlite_path)


def _external(store: SqliteBackend) -> sqlite3.Connection:
    return sqlite3.connect(_path(store), timeout=10, isolation_level=None)


class TestNewStore:
    async def test_the_table_is_created_with_the_prefix_index(self, store) -> None:
        assert _PREFIX_OPTION in _ddl(store._get_db())

    async def test_a_store_created_before_it_is_left_alone_at_open(self, tmp_path) -> None:
        cfg = StorageConfig(sqlite_path=tmp_path / "old.db")
        first = SqliteBackend(cfg, dimension=2)
        await first.initialize()
        await first.upsert_chunks([_chunk(tmp_path / "a.md", "octopus")])
        await first.close()
        _make_legacy(cfg.sqlite_path)

        reopened = SqliteBackend(cfg, dimension=2)
        await reopened.initialize()
        try:
            assert "prefix" not in _ddl(reopened._get_db())
            assert len(await reopened.bm25_search("octopus", top_k=5)) == 1
        finally:
            await reopened.close()


class TestRebuildRecreatesTheTable:
    async def test_a_legacy_table_gets_the_index_and_only_what_a_rebuild_writes(
        self, store, tmp_path
    ) -> None:
        expected = _fts_rows(store._get_db())  # written by upsert: what a rebuild writes
        new_store_ddl = _ddl(store._get_db())
        _make_legacy(_path(store), orphan=True, stale=True)
        found = _fts_rows(store._get_db())
        assert len(found) == len(_NOTES) + 1
        assert found[0] != expected[0]

        assert await store.rebuild_fts() == len(_NOTES)

        db = store._get_db()
        assert _PREFIX_OPTION in _ddl(db)
        # Created under its own name, so the stored text is a new store's.
        assert _ddl(db) == new_store_ddl
        assert _fts_rows(db) == expected
        _integrity_ok(_path(store))

    async def test_a_missing_table_is_created_and_filled(self, store) -> None:
        other = _external(store)
        try:
            other.execute("DROP TABLE chunks_fts")
        finally:
            other.close()

        assert await store.rebuild_fts() == len(_NOTES)
        assert _PREFIX_OPTION in _ddl(store._get_db())
        assert len(await store.bm25_search("octopus", top_k=5)) == 2


class TestAFailedPassLeavesTheTableItFound:
    async def test_a_failure_while_refilling_restores_the_legacy_table(
        self, store, monkeypatch
    ) -> None:
        _make_legacy(_path(store), orphan=True)
        ddl_before = _ddl(store._get_db())
        before = _fts_rows(store._get_db())

        real = fts_tokenizer.tokenize_for_fts
        tokenized: list[str] = []

        def fail_on_the_second_row(text, **kwargs):
            tokenized.append(text)
            if len(tokenized) == 2:
                raise RuntimeError("tokenizer broke mid-rebuild")
            return real(text, **kwargs)

        with monkeypatch.context() as patch:
            # One row per batch, so the first row is inserted before the failure.
            patch.setattr(sqlite_backend_mod, "_REBUILD_FTS_BATCH_SIZE", 1)
            patch.setattr(sqlite_backend_mod._fts, "tokenize_for_fts", fail_on_the_second_row)
            with pytest.raises(RuntimeError, match="mid-rebuild"):
                await store.rebuild_fts()
        assert len(tokenized) == 2

        db = store._get_db()
        assert _ddl(db) == ddl_before
        assert _fts_rows(db) == before
        _integrity_ok(_path(store))
        assert len(await store.bm25_search("octopus", top_k=5)) == 2

    async def test_a_view_of_that_name_fails_the_pass_and_stays(self, store) -> None:
        """``DROP TABLE`` refuses a view, so the pass ends before it writes."""
        other = _external(store)
        try:
            other.execute("DROP TABLE chunks_fts")
            other.execute("CREATE VIEW chunks_fts AS SELECT 'kept' AS content")
            ddl_before = _ddl(other)

            with pytest.raises(sqlite3.OperationalError, match="DROP VIEW"):
                await store.rebuild_fts()

            assert _ddl(other) == ddl_before
            # The failed pass released the write lock.
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

    async def test_a_redone_pass_that_then_fails_restores_it_too(self, store, monkeypatch) -> None:
        """The first pass is rolled back for a tokenizer switch, the second fails.

        A first pass that had committed its new table would be hidden by a
        second pass that succeeded, so the second one is made to fail.
        """
        _make_legacy(_path(store), orphan=True)
        ddl_before = _ddl(store._get_db())
        before = _fts_rows(store._get_db())
        real = fts_tokenizer.tokenize_for_fts
        passes: list[str] = []

        def switch_then_fail(text, **kwargs):
            if not passes:
                passes.append(kwargs["tokenizer"])
                # The value only has to differ at the pass's end; the second
                # pass fails before anything is tokenized with it.
                store.set_fts_tokenizer("kiwipiepy")
            if kwargs["tokenizer"] != passes[0]:
                raise RuntimeError("second pass failed")
            return real(text, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(sqlite_backend_mod._fts, "tokenize_for_fts", switch_then_fail)
            with pytest.raises(RuntimeError, match="second pass failed"):
                await store.rebuild_fts()
        store.set_fts_tokenizer("unicode61")

        assert passes == ["unicode61"]
        db = store._get_db()
        assert _ddl(db) == ddl_before
        assert _fts_rows(db) == before
        _integrity_ok(_path(store))


class TestSchemaIsCheckedUnderTheWriteLock:
    async def test_a_migration_committed_while_the_pass_waited_is_not_overwritten(
        self, store
    ) -> None:
        """The check before the lock passes; the one under it must refuse.

        Another process holds the write lock with a newer schema stamp not yet
        committed. The worker's first check reads the old stamp and passes, the
        pass waits for the lock, the stamp commits, and the pass gets the lock.
        """
        _make_legacy(_path(store))
        before = _fts_rows(store._get_db())
        first_check_done = threading.Event()
        real = store._check_schema_current
        passed: list[tuple[bool, bool]] = []  # (inside a transaction, force)
        refused: list[tuple[bool, bool, bool]] = []  # and: the write lock is taken

        def write_lock_is_taken() -> bool:
            probe = sqlite3.connect(_path(store), timeout=0, isolation_level=None)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
                return False
            except sqlite3.OperationalError:
                return True
            finally:
                probe.close()

        def spying(conn, *, force=False):
            if conn is store._db:
                return real(conn, force=force)
            seen = (conn.in_transaction, force)
            try:
                real(conn, force=force)
            except SchemaDowngradeError:
                refused.append((*seen, write_lock_is_taken()))
                raise
            passed.append(seen)
            first_check_done.set()

        store._check_schema_current = spying  # type: ignore[method-assign]

        other = _external(store)
        try:
            ddl_before = _ddl(other)
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "UPDATE _memtomem_meta SET value = ? WHERE key = 'schema_version'",
                (str(SCHEMA_VERSION + 1),),
            )
            rebuild = asyncio.create_task(store.rebuild_fts())
            assert await asyncio.to_thread(first_check_done.wait, 10)
            other.execute("COMMIT")

            with pytest.raises(SchemaDowngradeError):
                await rebuild

            # The check before the lock passed. The one that refused did not trust
            # a cached answer and ran with the write lock taken, which only the
            # pass can hold by then: the other process has committed.
            assert passed == [(False, True)]
            assert refused == [(True, True, True)]
            assert _ddl(other) == ddl_before
            assert _fts_rows(other) == before
        finally:
            other.close()


def _body(column: str, query: str, *, use_or: bool) -> str:
    terms = fts_tokenizer.tokenize_for_fts(
        query, for_query=True, use_or=use_or, tokenizer="unicode61"
    )
    return "{" + column + "} : (" + terms + ")"


# (column, query, use_or, number of rows it must match)
_MATCH_CASES = [
    ("content", "a", False, 3),  # one-character prefix
    ("content", "oc", False, 2),  # two
    ("content", "oct", False, 2),  # three
    ("content", "octo", False, 2),  # longer than the index covers
    ("content", "hearts", False, 1),
    ("content", "octopus hearts", False, 1),  # AND
    ("content", "octopus crabs zzzz", True, 2),  # OR
    ("content", "well-known", False, 1),  # quoted, no wildcard
    ("content", "AND", False, 3),  # keyword, quoted with a wildcard
    ("content", "예산", False, 1),
    ("source_file", "zebra", False, 1),
]


class TestTheIndexChangesNoResult:
    async def test_rows_and_raw_ranks_are_the_same_with_and_without_it(self, store) -> None:
        sql = (
            "SELECT c.id, fts.rank FROM chunks_fts fts JOIN chunks c ON c.rowid = fts.rowid "
            "WHERE chunks_fts MATCH ? ORDER BY fts.rank, c.id"
        )

        def run() -> list[list[tuple[str, float]]]:
            db = store._get_db()
            return [
                db.execute(sql, [_body(col, q, use_or=use_or)]).fetchall()
                for col, q, use_or, _ in _MATCH_CASES
            ]

        _make_legacy(_path(store))
        assert "prefix" not in _ddl(store._get_db())
        without = run()
        assert [len(r) for r in without] == [n for *_, n in _MATCH_CASES]
        ids = dict(store._get_db().execute("SELECT source_file, id FROM chunks").fetchall())
        by_name = {Path(source).name: chunk_id for source, chunk_id in ids.items()}
        assert [chunk_id for chunk_id, _ in without[4]] == [by_name["octopus.md"]]  # hearts
        assert {chunk_id for chunk_id, _ in without[6]} == {  # octopus OR crabs
            by_name["octopus.md"],
            by_name["ocean.md"],
        }
        assert [chunk_id for chunk_id, _ in without[10]] == [by_name["zebra-crossing.md"]]

        await store.rebuild_fts()
        assert _PREFIX_OPTION in _ddl(store._get_db())
        assert run() == without

    @pytest.mark.parametrize(
        ("query", "expected_sources"),
        [
            ("octopus hearts", ["octopus.md"]),  # the AND statement answers
            ("hearts crabs", ["ocean.md", "octopus.md"]),  # AND is empty, OR answers
            ("zebra", ["zebra-crossing.md"]),  # no content match, the file name answers
        ],
    )
    async def test_each_branch_of_the_search_ladder(self, store, query, expected_sources) -> None:
        async def run() -> list[tuple[str, float]]:
            hits = await store.bm25_search(query, top_k=10)
            return [(Path(h.chunk.metadata.source_file).name, h.score) for h in hits]

        _make_legacy(_path(store))
        without = await run()
        assert sorted(name for name, _ in without) == expected_sources

        await store.rebuild_fts()
        assert _PREFIX_OPTION in _ddl(store._get_db())
        assert await run() == without


class TestALiveBackendAcrossARebuild:
    async def test_readers_and_the_writer_use_the_new_table_without_reopening(
        self, store, tmp_path
    ) -> None:
        _make_legacy(_path(store))
        match = "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?"
        readers = list(store._read_pool)
        assert readers
        # Prepare the statements on every connection before the table is replaced.
        for conn in readers:
            assert conn.execute(match, ["{content} : (octopus*)"]).fetchone()[0] == 2
            assert "prefix" not in _ddl(conn)
        await store.upsert_chunks([_chunk(tmp_path / "plane-notes" / "pre.md", "walrus before")])

        snapshot = _external(store)
        try:
            snapshot.execute("BEGIN")
            assert "prefix" not in _ddl(snapshot)  # the read that fixes the snapshot

            assert await store.rebuild_fts() == len(_NOTES) + 1

            assert "prefix" not in _ddl(snapshot)
            assert snapshot.execute(match, ["{content} : (walrus*)"]).fetchone()[0] == 1
            snapshot.execute("COMMIT")
            assert _PREFIX_OPTION in _ddl(snapshot)
        finally:
            snapshot.close()

        await store.upsert_chunks([_chunk(tmp_path / "plane-notes" / "post.md", "narwhal after")])
        for conn in readers:
            assert _PREFIX_OPTION in _ddl(conn)
            assert conn.execute(match, ["{content} : (octopus*)"]).fetchone()[0] == 2
            assert conn.execute(match, ["{content} : (narwhal*)"]).fetchone()[0] == 1
        assert [h.chunk.content for h in await store.bm25_search("narwhal", top_k=5)] == [
            "narwhal after"
        ]
        _integrity_ok(_path(store))
