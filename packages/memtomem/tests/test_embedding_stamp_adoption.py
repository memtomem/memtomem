"""An empty dim=0 store adopts the configured embedding identity (#2416).

A store opened while the ``embedding`` config section was rejected — or under
``provider="none"`` — is stamped dimension 0. After the config names a real
provider, the ordinary component build (``create_storage``) takes the
configured identity when the store holds no ``chunks_vec`` and no chunk rows,
instead of reporting a mismatch whose ``apply-current`` reset would destroy
nothing. Recovery and probe opens (the ``SqliteBackend`` default) keep
observing the stamp as recorded.

Also pins the provider/model backfill: a stored provider ``none`` whose model
row is absent or empty is reported as ``none``/``""``, not completed with the
configured model and provider. Partial real-provider stamps remain unknown (#2422).
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.config import Mem2MemConfig, StorageConfig
from memtomem.errors import EmbeddingDimensionMismatchError, SchemaDowngradeError
from memtomem.storage.factory import create_storage
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_meta import MetaManager
from memtomem.storage.sqlite_schema import SCHEMA_VERSION

from .helpers import make_chunk, set_home

_E5 = "intfloat/multilingual-e5-small"
_POLICY = "onnx:v1:max_sequence_tokens=512:test"


def _config(db_path: Path, *, dimension: int = 384, model: str = _E5) -> Mem2MemConfig:
    cfg = Mem2MemConfig()
    cfg.storage.sqlite_path = db_path
    cfg.embedding.provider = "onnx"
    cfg.embedding.model = model
    cfg.embedding.dimension = dimension
    return cfg


def _onnx_backend(db_path: Path, *, adopt: bool, dimension: int = 384) -> SqliteBackend:
    return SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=dimension,
        embedding_provider="onnx",
        embedding_model=_E5,
        embedding_policy_fingerprint=_POLICY,
        embedding_max_sequence_tokens=512,
        adopt_unpopulated_embedding_stamp=adopt,
    )


async def _stamp_dim0(db_path: Path, *, chunks: int = 0) -> None:
    """Open once under ``provider=none`` — what a build under a rejected
    ``embedding`` section does — optionally writing BM25-only chunks."""
    storage = SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=0,
        embedding_provider="none",
        embedding_model="",
        embedding_policy_fingerprint="none:v1",
        embedding_max_sequence_tokens=1024,
    )
    await storage.initialize()
    try:
        if chunks:
            await storage.upsert_chunks(
                [make_chunk(f"bm25 only {i}", embedding=[]) for i in range(chunks)]
            )
    finally:
        await storage.close()


def _meta(db_path: Path) -> dict[str, str]:
    db = sqlite3.connect(str(db_path))
    try:
        return dict(
            db.execute(
                "SELECT key, value FROM _memtomem_meta WHERE key LIKE 'embedding_%'"
            ).fetchall()
        )
    finally:
        db.close()


def _tables(db_path: Path) -> set[str]:
    db = sqlite3.connect(str(db_path))
    try:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        db.close()


_STAMP_DIM0 = {
    "embedding_dimension": "0",
    "embedding_provider": "none",
    "embedding_policy_fingerprint": "none:v1",
    "embedding_max_sequence_tokens": "1024",
}


class TestAdoption:
    async def test_the_issue_sequence_adopts_and_writes_vectors(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        assert _meta(db_path) == _STAMP_DIM0

        storage = _onnx_backend(db_path, adopt=True)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            assert _meta(db_path) == {
                "embedding_dimension": "384",
                "embedding_provider": "onnx",
                "embedding_model": _E5,
                "embedding_policy_fingerprint": _POLICY,
                "embedding_max_sequence_tokens": "512",
            }
            assert "chunks_vec" in _tables(db_path)
            vector = [1.0] + [0.0] * 383
            await storage.upsert_chunks([make_chunk("dense now", embedding=vector)])
            hits = await storage.dense_search(vector, top_k=1)
            assert [hit.chunk.content for hit in hits] == ["dense now"]
        finally:
            await storage.close()

    async def test_create_storage_opts_in(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        storage = create_storage(_config(db_path))
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            assert _meta(db_path)["embedding_dimension"] == "384"
        finally:
            await storage.close()

    async def test_default_open_observes_the_stamp(self, tmp_path: Path) -> None:
        """Recovery and probe callers construct without the flag."""
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        with pytest.raises(EmbeddingDimensionMismatchError):
            await _onnx_backend(db_path, adopt=False).initialize()
        assert _meta(db_path) == _STAMP_DIM0

    async def test_a_chunk_blocks_adoption(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path, chunks=1)
        before = _meta(db_path)
        with pytest.raises(EmbeddingDimensionMismatchError):
            await _onnx_backend(db_path, adopt=True).initialize()
        assert _meta(db_path) == before
        assert "chunks_vec" not in _tables(db_path)

    async def test_a_store_emptied_after_indexing_is_adopted(self, tmp_path: Path) -> None:
        """Eligibility is current emptiness, not history. Once a dim=0 store's
        chunks are deleted it holds no vectors or chunks, so the reset still
        has nothing to destroy or re-index."""
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path, chunks=2)
        storage = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=0,
            embedding_provider="none",
            embedding_model="",
            embedding_policy_fingerprint="none:v1",
        )
        await storage.initialize()
        try:
            assert await storage.delete_by_source(Path("/tmp/test.md")) == 2
        finally:
            await storage.close()

        storage = _onnx_backend(db_path, adopt=True)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            assert _meta(db_path)["embedding_dimension"] == "384"
        finally:
            await storage.close()

    async def test_an_existing_vector_table_blocks_adoption(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        db = sqlite3.connect(str(db_path))
        db.enable_load_extension(True)
        import sqlite_vec

        sqlite_vec.load(db)
        db.execute("CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[8])")
        db.commit()
        db.close()
        with pytest.raises(EmbeddingDimensionMismatchError):
            await _onnx_backend(db_path, adopt=True).initialize()
        assert _meta(db_path)["embedding_dimension"] == "0"

    async def test_a_meta_only_store_is_not_adopted(self, tmp_path: Path) -> None:
        """No ``chunks`` table is not proof of emptiness — the degraded-mode
        fixture has exactly this shape and must keep reaching degraded mode."""
        db_path = tmp_path / "m.db"
        db = sqlite3.connect(str(db_path))
        db.execute("CREATE TABLE _memtomem_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.executemany(
            "INSERT INTO _memtomem_meta VALUES (?, ?)",
            [("embedding_dimension", "0"), ("embedding_provider", "none")],
        )
        db.commit()
        db.close()
        with pytest.raises(EmbeddingDimensionMismatchError):
            await _onnx_backend(db_path, adopt=True).initialize()
        assert _meta(db_path)["embedding_dimension"] == "0"

    async def test_a_fresh_store_is_stamped_by_create_tables(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        storage = _onnx_backend(db_path, adopt=True)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            assert _meta(db_path)["embedding_dimension"] == "384"
        finally:
            await storage.close()

    async def test_an_adopted_store_is_not_adopted_again(self, tmp_path: Path) -> None:
        """A second configuration meets the first one's stamp, not dim 0."""
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        first = _onnx_backend(db_path, adopt=True)
        await first.initialize()
        await first.close()

        second = _onnx_backend(db_path, adopt=True, dimension=768)
        await second.initialize()
        try:
            mismatch = second.embedding_mismatch
            assert mismatch is not None and mismatch["dimension_mismatch"]
            assert _meta(db_path)["embedding_dimension"] == "384"
        finally:
            await second.close()

    async def test_a_newer_schema_is_refused_before_adoption(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        db = sqlite3.connect(str(db_path))
        db.execute(
            "UPDATE _memtomem_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
        assert db.total_changes == 1
        db.commit()
        db.close()
        with pytest.raises(SchemaDowngradeError):
            await _onnx_backend(db_path, adopt=True).initialize()
        assert _meta(db_path) == _STAMP_DIM0

    async def test_a_failed_adoption_rolls_everything_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path)
        # A leftover vec0 shadow table the adoption drops — it must come back.
        db = sqlite3.connect(str(db_path))
        db.execute("CREATE TABLE chunks_vec_info (key TEXT PRIMARY KEY, value ANY)")
        db.commit()
        db.close()

        real = MetaManager.reset_embedding_meta

        def fail_after_writing(self, *args, **kwargs):
            real(self, *args, **kwargs)
            raise RuntimeError("injected")

        monkeypatch.setattr(MetaManager, "reset_embedding_meta", fail_after_writing)
        with pytest.raises(Exception) as excinfo:
            await _onnx_backend(db_path, adopt=True).initialize()
        # initialize classifies startup failures; the injected one is the cause.
        assert str(excinfo.value.__cause__) == "injected"
        assert _meta(db_path) == _STAMP_DIM0
        assert "chunks_vec_info" in _tables(db_path)
        assert "chunks_vec" not in _tables(db_path)

    def test_eligibility_is_read_under_the_write_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A chunk committed while the adopter waits for the lock blocks it.

        Read before the lock, the store would look empty (the writer's insert
        is not yet committed) and the chunk would land in a store stamped
        with an identity its content never had.
        """
        db_path = tmp_path / "m.db"
        asyncio.run(_stamp_dim0(db_path))

        writer = sqlite3.connect(str(db_path), check_same_thread=False)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO chunks (id, content, content_hash, source_file, created_at, updated_at) "
            "VALUES ('c1', 'late', 'h1', '/tmp/late.md', '2026-01-01T00:00:00+00:00', "
            "'2026-01-01T00:00:00+00:00')"
        )
        hold_s = 0.5
        committed = threading.Event()
        releasers: list[threading.Thread] = []
        read_inside_transaction: list[bool] = []

        def release() -> None:
            time.sleep(hold_s)
            writer.commit()
            committed.set()

        # Start the countdown only once the adopter is about to take the
        # lock, so the writer cannot have committed before adoption began.
        real_idle = SqliteBackend._require_transaction_idle

        def idle_then_release(self, operation: str) -> None:
            real_idle(self, operation)
            if operation == "adopt_unpopulated_embedding_stamp":
                releasers.append(threading.Thread(target=release))
                releasers[-1].start()

        real_get_meta = MetaManager.get_meta

        def recording_get_meta(self, key: str):
            if key == "embedding_dimension" and releasers:
                read_inside_transaction.append(self._get_db().in_transaction)
            return real_get_meta(self, key)

        monkeypatch.setattr(SqliteBackend, "_require_transaction_idle", idle_then_release)
        monkeypatch.setattr(MetaManager, "get_meta", recording_get_meta)
        try:
            with pytest.raises(EmbeddingDimensionMismatchError):
                asyncio.run(_onnx_backend(db_path, adopt=True).initialize())
        finally:
            for thread in releasers:
                thread.join()
            if not committed.is_set():
                writer.rollback()
            writer.close()
        # Witnesses: the adoption path ran, and its eligibility read happened
        # inside the adopter's BEGIN IMMEDIATE — deterministic, unlike timing
        # the writer's commit. Whether the writer's chunk landed before or
        # during the wait, the locked read sees it.
        assert len(releasers) == 1
        assert read_inside_transaction[:1] == [True]
        assert _meta(db_path)["embedding_dimension"] == "0"


class TestRecordedIdentityIsNotCompleted:
    async def test_stored_none_is_reported_as_recorded(self, tmp_path: Path) -> None:
        """#2416's second defect: the backfill wrote the configured provider
        and model over a stored ``none`` whose model row was absent."""
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path, chunks=1)
        for _ in range(2):  # reopening must not complete the identity either
            storage = _onnx_backend(db_path, adopt=True)
            storage._strict_dim_check = False
            await storage.initialize()
            try:
                mismatch = storage.embedding_mismatch
                assert mismatch is not None
                assert (mismatch["stored"]["provider"], mismatch["stored"]["model"]) == (
                    "none",
                    "",
                )
                info = storage.stored_embedding_info
                assert (info["provider"], info["model"]) == ("none", "")
            finally:
                await storage.close()
            assert "embedding_model" not in _meta(db_path)
            assert _meta(db_path)["embedding_provider"] == "none"

    async def test_an_explicit_empty_model_is_reported_as_recorded(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        await _stamp_dim0(db_path, chunks=1)
        db = sqlite3.connect(str(db_path))
        db.execute("INSERT INTO _memtomem_meta VALUES ('embedding_model', '')")
        db.commit()
        db.close()
        storage = _onnx_backend(db_path, adopt=False)
        storage._strict_dim_check = False
        await storage.initialize()
        try:
            info = storage.stored_embedding_info
            assert (info["provider"], info["model"]) == ("none", "")
        finally:
            await storage.close()

    @pytest.mark.parametrize("adopt", [False, True])
    @pytest.mark.parametrize(
        ("provider", "model"),
        [
            ("onnx", None),
            ("ollama", None),
            ("onnx", ""),
            ("ollama", ""),
            (None, _E5),
            (None, "old-model"),
            ("", _E5),
            ("", "old-model"),
            ("", None),
            (None, ""),
            ("", ""),
        ],
    )
    async def test_partial_stamps_preserve_identity_and_data(
        self, tmp_path: Path, provider: str | None, model: str | None, adopt: bool
    ) -> None:
        db_path = tmp_path / "m.db"
        storage = _onnx_backend(db_path, adopt=False)
        await storage.initialize()
        vector = [1.0] + [0.0] * 383
        await storage.upsert_chunks([make_chunk("preserved evidence", embedding=vector)])
        await storage.close()
        with sqlite3.connect(db_path) as db:
            db.execute(
                "DELETE FROM _memtomem_meta WHERE key IN ('embedding_provider', 'embedding_model')"
            )
            for key, value in (("embedding_provider", provider), ("embedding_model", model)):
                if value is not None:
                    db.execute("INSERT INTO _memtomem_meta VALUES (?, ?)", (key, value))
            info = MetaManager(lambda: db).stored_embedding_info(384, "onnx", _E5)
            assert (info["provider"], info["model"]) == (provider or "", model or "")
        before = _meta(db_path)

        for _ in range(2):
            storage = _onnx_backend(db_path, adopt=adopt)
            await storage.initialize()
            try:
                info = storage.stored_embedding_info
                mismatch = storage.embedding_mismatch
                assert mismatch is not None and mismatch["model_mismatch"]
                assert (info["provider"], info["model"]) == (provider or "", model or "")
                assert mismatch["stored"]["provider"] == info["provider"]
                assert mismatch["stored"]["model"] == info["model"]
                assert await storage.get_dense_coverage() == {"total": 1, "with_dense": 1}
                hits = await storage.bm25_search("preserved")
                assert [hit.chunk.content for hit in hits] == ["preserved evidence"]
                # Read the vector directly: search pipelines intentionally suppress dense retrieval.
                hits = await storage.dense_search(vector, top_k=1)
                assert [hit.chunk.content for hit in hits] == ["preserved evidence"]
            finally:
                await storage.close()
            assert _meta(db_path) == before

        storage = _onnx_backend(db_path, adopt=adopt)
        await storage.initialize()
        try:
            await storage.reset_embedding_meta(384, "onnx", _E5, _POLICY, 512)
            assert storage.embedding_mismatch is None
            assert await storage.get_dense_coverage() == {"total": 1, "with_dense": 0}
        finally:
            await storage.close()
        storage = _onnx_backend(db_path, adopt=adopt)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            assert storage.stored_embedding_info["provider"] == "onnx"
            assert storage.stored_embedding_info["model"] == _E5
        finally:
            await storage.close()

    async def test_a_store_with_neither_key_is_still_backfilled(self, tmp_path: Path) -> None:
        db_path = tmp_path / "m.db"
        storage = _onnx_backend(db_path, adopt=False)
        await storage.initialize()
        await storage.close()
        db = sqlite3.connect(str(db_path))
        db.execute(
            "DELETE FROM _memtomem_meta WHERE key IN ('embedding_provider', 'embedding_model')"
        )
        db.commit()
        db.close()

        storage = _onnx_backend(db_path, adopt=False)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
        finally:
            await storage.close()
        meta = _meta(db_path)
        assert (meta["embedding_provider"], meta["embedding_model"]) == ("onnx", _E5)


@pytest.mark.parametrize(
    ("provider", "model"),
    [("onnx", None), (None, _E5), ("onnx", ""), ("", _E5), ("", "")],
)
async def test_empty_partial_stamp_is_not_adopted(tmp_path, provider, model):
    db_path = tmp_path / "m.db"
    await _stamp_dim0(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "DELETE FROM _memtomem_meta WHERE key IN ('embedding_provider', 'embedding_model')"
        )
        for key, value in (("embedding_provider", provider), ("embedding_model", model)):
            if value is not None:
                db.execute("INSERT INTO _memtomem_meta VALUES (?, ?)", (key, value))
    before = _meta(db_path)
    storage = _onnx_backend(db_path, adopt=True)
    with pytest.raises(EmbeddingDimensionMismatchError):
        await storage.initialize()
    assert _meta(db_path) == before
    assert "chunks_vec" not in _tables(db_path)
    storage = _onnx_backend(db_path, adopt=True)
    storage._strict_dim_check = False
    await storage.initialize()
    try:
        assert storage.embedding_mismatch["model_mismatch"]
        assert storage.stored_embedding_info["dimension"] == 0
    finally:
        await storage.close()
    assert _meta(db_path) == before
    assert "chunks_vec" not in _tables(db_path)


@pytest.mark.parametrize("model", ["", " "])
async def test_incomplete_configured_embedding_is_not_adopted(tmp_path, model):
    db_path = tmp_path / "m.db"
    await _stamp_dim0(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO _memtomem_meta VALUES (?, ?)",
            ("embedding_model", "model-a"),
        )

    before = _meta(db_path)
    cfg = _config(db_path, dimension=8, model=model)
    cfg.embedding.provider = "openai"
    storage = create_storage(cfg)
    with pytest.raises(EmbeddingDimensionMismatchError):
        await storage.initialize()

    assert _meta(db_path) == before
    assert "chunks_vec" not in _tables(db_path)


async def test_empty_store_without_identity_rows_still_adopts(tmp_path):
    db_path = tmp_path / "m.db"
    await _stamp_dim0(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute(
            "DELETE FROM _memtomem_meta WHERE key IN ('embedding_provider', 'embedding_model')"
        )
    storage = _onnx_backend(db_path, adopt=True)
    await storage.initialize()
    try:
        assert storage.embedding_mismatch is None
        assert storage.stored_embedding_info["dimension"] == 384
    finally:
        await storage.close()


@pytest.mark.parametrize(("provider", "model"), [("", ""), ("none", "")])
async def test_partial_stamp_mismatches_even_without_configured_model(tmp_path, provider, model):
    db_path = tmp_path / "m.db"
    await _stamp_dim0(db_path)
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE _memtomem_meta SET value='ollama' WHERE key='embedding_provider'")
    storage = SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=0,
        embedding_provider=provider,
        embedding_model=model,
    )
    await storage.initialize()
    try:
        assert storage.embedding_mismatch["model_mismatch"]
        assert storage.embedding_mismatch["stored"]["provider"] == "ollama"
        assert storage.embedding_mismatch["stored"]["model"] == ""
    finally:
        await storage.close()


def test_embedding_reset_status_does_not_adopt(tmp_path: Path, monkeypatch) -> None:
    """``mm embedding-reset`` (default ``--mode status``) is a recovery tool:
    it must report the recorded stamp, not rewrite it."""
    from memtomem.cli import _bootstrap, cli

    for var in [k for k in os.environ if k.startswith("MEMTOMEM_")]:
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    (home / ".memtomem").mkdir(parents=True)
    monkeypatch.chdir(home)
    set_home(monkeypatch, home)
    config_path = home / ".memtomem" / "config.json"
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", config_path)
    db_path = home / ".memtomem" / "memtomem.db"
    config_path.write_text(
        '{"storage": {"sqlite_path": "%s"}, '
        '"embedding": {"provider": "onnx", "model": "%s"}}' % (db_path.as_posix(), _E5),
        encoding="utf-8",
    )
    asyncio.run(_stamp_dim0(db_path))

    result = CliRunner().invoke(cli, ["embedding-reset"])

    assert result.exit_code == 0, result.output
    assert _meta(db_path) == _STAMP_DIM0


class TestPreCaseFoldStamps:
    """Stores stamped with a cased E5 id before #2602.

    Before the fix that spelling skipped the E5 profile, so its stamp carries
    the generic ONNX policy. Seed exactly that stamp; building from the fixed
    fingerprint would not reproduce the state a user's store is in.
    """

    _ODD = "intfloat/Multilingual-E5-Small"
    _PRE_FIX_POLICY = "onnx:v1:max_sequence_tokens=1024"

    async def _stamp_pre_fix(self, db_path: Path, *, dimension: int) -> None:
        """Open the way pre-fix ``create_storage`` did for that config."""
        storage = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=dimension,
            embedding_provider="onnx",
            embedding_model=self._ODD,
            embedding_policy_fingerprint=self._PRE_FIX_POLICY,
            embedding_max_sequence_tokens=1024,
        )
        if dimension:
            await storage.initialize()
            await storage.close()
        else:
            # Without the profile the dimension was 0: the first open stamps
            # the store, then refuses it.
            with pytest.raises(EmbeddingDimensionMismatchError):
                await storage.initialize()
        assert _meta(db_path) == {
            "embedding_dimension": str(dimension),
            "embedding_provider": "onnx",
            "embedding_model": self._ODD,
            "embedding_policy_fingerprint": self._PRE_FIX_POLICY,
            "embedding_max_sequence_tokens": "1024",
        }

    async def test_an_empty_dim0_stamp_is_adopted_with_the_e5_policy(self, tmp_path: Path) -> None:
        from memtomem.config import embedding_policy_fingerprint

        db_path = tmp_path / "m.db"
        await self._stamp_pre_fix(db_path, dimension=0)

        cfg = _config(db_path, model=self._ODD)
        storage = create_storage(cfg)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            policy = _meta(db_path)["embedding_policy_fingerprint"]
            assert policy == embedding_policy_fingerprint(cfg.embedding)
            assert ":e5=" in policy
            assert _meta(db_path)["embedding_dimension"] == "384"
            assert "chunks_vec" in _tables(db_path)
        finally:
            await storage.close()

    async def test_an_explicit_384_stamp_is_a_policy_mismatch_until_apply_current(
        self, tmp_path: Path
    ) -> None:
        """The model now matches, but the stored policy predates the E5 profile.
        Adoption stays dim=0-only (#2423); ``apply-current`` clears it, and on
        an empty store deletes nothing."""
        from types import SimpleNamespace

        from memtomem.config import embedding_policy_fingerprint
        from memtomem.server.helpers import _check_embedding_mismatch

        db_path = tmp_path / "m.db"
        await self._stamp_pre_fix(db_path, dimension=384)

        cfg = _config(db_path, model=self._ODD)
        storage = create_storage(cfg)
        await storage.initialize()
        try:
            mismatch = storage.embedding_mismatch
            assert mismatch is not None
            assert mismatch["model_mismatch"] is False
            assert mismatch["policy_mismatch"] is True
            gate = SimpleNamespace(storage=SimpleNamespace(embedding_mismatch=mismatch))
            assert _check_embedding_mismatch(gate) is not None
            # What ``mm embedding-reset --mode apply-current`` calls.
            await storage.reset_embedding_meta(
                dimension=cfg.embedding.dimension,
                provider=cfg.embedding.provider,
                model=cfg.embedding.model,
                policy_fingerprint=embedding_policy_fingerprint(cfg.embedding),
                max_sequence_tokens=cfg.embedding.max_sequence_tokens,
            )
        finally:
            await storage.close()

        storage = create_storage(cfg)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
        finally:
            await storage.close()


async def test_reset_counts_see_a_table_created_after_open(tmp_path: Path) -> None:
    """The reset wording counts vectors from the file, not the open-time flag (#2423).

    A backend that opened a dim-0 store saw no ``chunks_vec``. Another
    connection then creates it and writes a vector row. ``get_vector_count``
    still answers 0 from its flag (pinned in ``test_storage_extended``), so the
    wording must not use it: the reset of this store drops a row.
    """
    import struct

    import sqlite_vec

    from memtomem.embedding.identity import embedding_reset_counts, store_has_nothing_to_reset

    db_path = tmp_path / "m.db"
    await _stamp_dim0(db_path)
    storage = SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=0,
        embedding_provider="none",
        embedding_model="",
        embedding_policy_fingerprint="none:v1",
    )
    await storage.initialize()
    try:
        assert await embedding_reset_counts(storage) == (0, 0)

        other = sqlite3.connect(str(db_path))
        other.enable_load_extension(True)
        sqlite_vec.load(other)
        other.execute("CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[4])")
        other.execute(
            "INSERT INTO chunks_vec(rowid, embedding) VALUES (7, ?)",
            (struct.pack("4f", 1, 0, 0, 0),),
        )
        other.commit()
        other.close()

        assert await storage.get_vector_count() == 0
        counts = await embedding_reset_counts(storage)
        assert counts == (0, 1)
        assert store_has_nothing_to_reset(*counts) is False
    finally:
        await storage.close()


# ── Restamping without asking (mm setup, mm init's fallback) ──────────


@pytest.mark.parametrize(
    ("chunk", "vector", "restamped"),
    [
        (False, False, True),
        (True, False, True),
        (True, True, False),
        (False, True, False),
    ],
)
async def test_a_restamp_is_made_only_where_it_deletes_nothing(
    tmp_path: Path, chunk: bool, vector: bool, restamped: bool
) -> None:
    storage = SqliteBackend(
        StorageConfig(sqlite_path=tmp_path / "m.db"),
        dimension=4,
        embedding_provider="onnx",
        embedding_model="old",
    )
    await storage.initialize()
    try:
        expected = await storage.read_embedding_stamp_fresh()
        if chunk:
            await storage.upsert_chunks([make_chunk(embedding=[0.1] * 4 if vector else [])])
        elif vector:
            db = storage._get_db()
            db.execute("INSERT INTO chunks_vec(rowid, embedding) VALUES (9, '[1, 2, 3, 4]')")
            db.commit()
        before = await storage.read_embedding_stamp_fresh()
        assert before["vectors"] == int(vector)
        saved: list[bool] = []

        done = await storage.restamp_vectorless_store(
            expected,
            before_commit=lambda: saved.append(True),
            dimension=8,
            provider="onnx",
            model="new",
            policy_fingerprint="p",
            max_sequence_tokens=None,
        )

        after = await storage.read_embedding_stamp_fresh()
        assert done is restamped
        assert saved == [True] * restamped
        if restamped:
            assert (after["dimension"], after["model"]) == (8, "new")
        else:
            assert after == before
            assert storage._dimension == 4
        assert not storage._get_db().in_transaction
    finally:
        await storage.close()


async def test_a_restamp_refuses_a_stamp_another_process_wrote(tmp_path: Path) -> None:
    config = StorageConfig(sqlite_path=tmp_path / "m.db")
    storage, other = SqliteBackend(config, dimension=0), SqliteBackend(config, dimension=0)
    await storage.initialize()
    await other.initialize()
    try:
        expected = await storage.read_embedding_stamp_fresh()
        await other.reset_embedding_meta(8, "ollama", "theirs")

        assert not await storage.restamp_vectorless_store(
            expected,
            before_commit=lambda: pytest.fail("saved"),
            dimension=4,
            provider="onnx",
            model="new",
            policy_fingerprint="p",
            max_sequence_tokens=None,
        )
        assert (await storage.read_embedding_stamp_fresh())["model"] == "theirs"
    finally:
        await storage.close()
        await other.close()


async def test_a_restamp_to_keyword_search_leaves_no_model_name(tmp_path: Path) -> None:
    storage = SqliteBackend(
        StorageConfig(sqlite_path=tmp_path / "m.db"),
        dimension=4,
        embedding_provider="onnx",
        embedding_model="old",
    )
    await storage.initialize()
    try:
        assert await storage.restamp_vectorless_store(
            await storage.read_embedding_stamp_fresh(),
            before_commit=lambda: None,
            dimension=0,
            provider="none",
            model="",
            policy_fingerprint="p",
            max_sequence_tokens=None,
        )
        assert await storage.read_embedding_stamp_fresh() == {
            "dimension": 0,
            "provider": "none",
            "model": "",
            "policy_fingerprint": "p",
            "max_sequence_tokens": None,
            "vectors": 0,
        }
        assert storage._embedding_model == ""
    finally:
        await storage.close()
