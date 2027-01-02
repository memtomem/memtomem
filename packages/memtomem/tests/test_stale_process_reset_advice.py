"""A process older than the store's embedding stamp is not told to reset it (#4444).

When another process resets the store to a new model, a process that was
already running has its next vector write refused (#2620, #3294). Its advice
then named ``apply-current``, which from that process applies the old model
and deletes the new model's vectors. The backend now records whether the stamp
is still the one it read at open, and every text built from that record says
to restart instead.
"""

from __future__ import annotations

import ast
import json
import os
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import sqlite_vec

import memtomem
from helpers import make_chunk, set_home
from memtomem.config import (
    EmbeddingConfig,
    MMRConfig,
    SearchConfig,
    SessionSummaryConfig,
    StorageConfig,
    embedding_policy_fingerprint,
)
from memtomem.embedding.identity import (
    STALE_PROCESS_FIX,
    EmbeddingIdentity,
    bind_embedding_identity,
    embedding_mismatch_config_fix,
)
from memtomem.errors import EmbeddingPolicyChangedError, StaleQueryEmbeddingError
from memtomem.search.pipeline import SearchPipeline
from memtomem.server.component_factory import close_components, create_components
from memtomem.server.context import AppContext
from memtomem.server.helpers import _check_embedding_mismatch, _dim_mismatch_hint
from memtomem.server.tools.status_config import mem_embedding_reset, mem_stats, mem_status
from memtomem.server.tools.watchdog import mem_watchdog
from memtomem.services.search_service import dense_degraded_hint
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import serialize_f32
from memtomem.web.routes.chunks import _SIMILAR_STALE_DETAIL, _similar_mismatch_detail

DIM = 8
VEC = [1.0] + [0.0] * (DIM - 1)

#: The clause, written out here so that a change to it is a change to this file.
RESTART = (
    "restart this process after checking its configuration against the stored embedding "
    "settings, which changed while it was running; a reset from this process could delete "
    "existing vectors"
)


def test_the_clause_is_the_one_pinned_here():
    assert STALE_PROCESS_FIX == RESTART


def _identity(model: str, *, dimension: int = DIM, policy: str | None = None) -> EmbeddingIdentity:
    """An Ollama identity with the policy the config of that model produces."""
    config = EmbeddingConfig(provider="ollama", model=model, dimension=dimension)
    return EmbeddingIdentity(
        "ollama", model, dimension, policy or embedding_policy_fingerprint(config)
    )


OLD = _identity("model-old")
NEW = _identity("model-new")
THIRD = _identity("model-third")


def _backend(db_path: Path, identity: EmbeddingIdentity = OLD, **kwargs) -> SqliteBackend:
    return SqliteBackend(
        StorageConfig(sqlite_path=db_path),
        dimension=identity.dimension,
        embedding_provider=identity.provider,
        embedding_model=identity.model,
        embedding_policy_fingerprint=identity.policy_fingerprint,
        embedding_max_sequence_tokens=0,
        **kwargs,
    )


def _peer_switches(db_path: Path, identity: EmbeddingIdentity, **extra_rows: str) -> None:
    """What another process's reset and forced re-index leave behind, in one commit."""
    db = sqlite3.connect(db_path, isolation_level=None)
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DROP TABLE IF EXISTS chunks_vec")
        db.execute(
            f"CREATE VIRTUAL TABLE chunks_vec USING vec0(embedding float[{identity.dimension}])"
        )
        vector = [0.0, 1.0] + [0.0] * (identity.dimension - 2)
        for (rowid,) in db.execute("SELECT rowid FROM chunks").fetchall():
            db.execute("INSERT INTO chunks_vec VALUES (?,?)", (rowid, serialize_f32(vector)))
        rows = {
            "embedding_provider": identity.provider,
            "embedding_model": identity.model,
            "embedding_dimension": str(identity.dimension),
            "embedding_policy_fingerprint": identity.policy_fingerprint,
            **extra_rows,
        }
        for key, value in rows.items():
            db.execute("INSERT OR REPLACE INTO _memtomem_meta VALUES (?,?)", (key, value))
        db.execute("COMMIT")
    finally:
        db.close()


async def _refused_write(storage: SqliteBackend) -> EmbeddingPolicyChangedError:
    """Write one vector and return the refusal; fails when the write is accepted."""
    with pytest.raises(EmbeddingPolicyChangedError) as raised:
        await storage.upsert_chunks([make_chunk("late note", embedding=VEC, source="late.md")])
    return raised.value


class _CommitFails:
    """The writer connection, with a commit that fails after everything else worked."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db

    def __getattr__(self, name: str):
        return getattr(self._db, name)

    def commit(self) -> None:
        raise sqlite3.OperationalError("disk I/O error")


def _peer_commits_when_read_unlocked(storage: SqliteBackend, db_path: Path) -> None:
    """Make a stamp read outside a transaction see another process's commit first.

    A backend that reads its new baseline after releasing the write lock can
    read a stamp another process committed in between, and take it for its own.
    """
    real = storage._read_stamp_rows

    def read(db):
        if not db.in_transaction:
            _peer_switches(db_path, NEW)
        return real(db)

    storage._read_stamp_rows = read  # type: ignore[method-assign]


async def _seed(db_path: Path, identity: EmbeddingIdentity) -> None:
    storage = _backend(db_path, identity)
    await storage.initialize()
    await storage.upsert_chunks(
        [make_chunk(f"alpha note {n}", embedding=VEC, source=f"{n}.md") for n in range(3)]
    )
    await storage.close()


# ---------------------------------------------------------------------------
# What the backend records: is the stamp still the one it read or wrote?
# ---------------------------------------------------------------------------


def _changed(storage: SqliteBackend) -> bool:
    mismatch = storage.embedding_mismatch
    assert mismatch is not None
    return mismatch["changed_while_open"]


@pytest.fixture
async def opened(tmp_path, request):
    """``(db_path, backend)``: a store stamped by the param, opened under model-old."""
    stamped = getattr(request, "param", OLD)
    db_path = tmp_path / "shared.db"
    await _seed(db_path, stamped)
    storage = _backend(db_path, OLD)
    await storage.initialize()
    try:
        yield db_path, storage
    finally:
        await storage.close()


from_open = pytest.mark.parametrize("opened", [NEW], indirect=True)


class TestProvenance:
    async def test_a_stamp_that_changes_under_a_clean_open(self, opened):
        db_path, storage = opened
        assert storage.embedding_mismatch is None
        _peer_switches(db_path, NEW)

        await _refused_write(storage)
        assert _changed(storage) is True
        await _refused_write(storage)
        assert _changed(storage) is True

        # Another kind of mismatch on top: the record is rewritten, the answer is not.
        _peer_switches(db_path, _identity("model-new", dimension=16))
        await _refused_write(storage)
        mismatch = storage.embedding_mismatch
        assert (mismatch["dimension_mismatch"], mismatch["changed_while_open"]) == (True, True)

    @from_open
    async def test_a_mismatch_found_at_open_is_not_a_change(self, opened):
        _, storage = opened
        assert _changed(storage) is False
        await _refused_write(storage)
        assert _changed(storage) is False
        await _refused_write(storage)
        assert _changed(storage) is False

    @from_open
    async def test_a_mismatch_from_open_whose_stamp_then_moves(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, THIRD)
        await _refused_write(storage)
        assert storage.embedding_mismatch["stored"]["model"] == "model-third"
        assert _changed(storage) is True

        # Back to the stamp read at open: it has still been somewhere else.
        _peer_switches(db_path, NEW)
        await _refused_write(storage)
        assert storage.embedding_mismatch["stored"]["model"] == "model-new"
        assert _changed(storage) is True
        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(VEC, probe_identity=OLD)
        assert raised.value.mismatch["changed_while_open"] is True

    @from_open
    async def test_this_process_reset_moves_the_baseline(self, opened):
        db_path, storage = opened
        _peer_commits_when_read_unlocked(storage, db_path)
        await storage.reset_embedding_meta(
            dimension=OLD.dimension,
            provider=OLD.provider,
            model=OLD.model,
            policy_fingerprint=OLD.policy_fingerprint,
        )
        del storage._read_stamp_rows
        assert storage.embedding_mismatch is None
        assert storage._stamp_baseline["embedding_model"] == "model-old"

        # The stamp read at open returns, but this process has written another since.
        _peer_switches(db_path, NEW)
        await _refused_write(storage)
        assert _changed(storage) is True

    async def test_a_policy_this_process_adopted_moves_the_baseline(self, tmp_path):
        """A revert can write the policy row (``confirm_embedding_stamp``)."""
        db_path = tmp_path / "empty.db"
        seed = _backend(db_path, NEW)
        await seed.initialize()
        await seed.close()
        storage = _backend(db_path, OLD)
        await storage.initialize()
        try:
            expected = await storage.read_embedding_stamp_fresh()
            _peer_commits_when_read_unlocked(storage, db_path)
            assert storage.confirm_embedding_stamp(expected, adopt_policy="ollama:adopted")
            del storage._read_stamp_rows
            assert storage._stamp_baseline["embedding_policy_fingerprint"] == "ollama:adopted"
            storage.clear_embedding_mismatch()
            storage._embedding_policy_fingerprint = OLD.policy_fingerprint

            _peer_switches(db_path, NEW)  # the policy row read at open is back
            await _refused_write(storage)
            assert _changed(storage) is True
        finally:
            await storage.close()

    @from_open
    async def test_the_token_cap_row_is_not_part_of_the_stamp(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, NEW, embedding_max_sequence_tokens="512")
        await _refused_write(storage)
        assert _changed(storage) is False

    async def test_a_partial_identity_this_process_stamped_is_not_a_change(self, tmp_path):
        """A provider with no model stamps half an identity, which the fence then refuses."""
        partial = _identity("")
        storage = _backend(tmp_path / "fresh.db", partial)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is None
            await _refused_write(storage)
            mismatch = storage.embedding_mismatch
            assert mismatch["changed_while_open"] is False
            assert embedding_mismatch_config_fix(mismatch) == (
                "set embedding.model in your configuration, then restart any running "
                "MCP server and `mm web`"
            )
        finally:
            await storage.close()

    async def test_clearing_the_record_clears_the_answer(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, NEW)
        await _refused_write(storage)
        assert storage._mismatch_changed_while_open is True
        storage.clear_embedding_mismatch()
        assert storage._mismatch_changed_while_open is False

    @from_open
    async def test_a_failed_stamp_read_undoes_the_reset(self, opened):
        """The read after the new stamp sits inside the transaction, so its failure rolls back.

        The first read only checks for a stale process, before anything changes (#4465).
        """
        _, storage = opened
        before = await storage.read_embedding_stamp_fresh()
        real = storage._read_stamp_rows
        reads = []

        def fail_the_second(db):
            reads.append(real(db))
            if len(reads) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return reads[-1]

        storage._read_stamp_rows = fail_the_second  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await storage.reset_embedding_meta(
                dimension=THIRD.dimension,
                provider=THIRD.provider,
                model=THIRD.model,
                policy_fingerprint=THIRD.policy_fingerprint,
            )
        del storage._read_stamp_rows

        assert len(reads) == 2
        assert reads[1]["embedding_model"] == THIRD.model  # the new stamp was there to undo
        assert await storage.read_embedding_stamp_fresh() == before
        assert before["model"] == "model-new" and before["vectors"] == 3
        assert storage._embedding_model == "model-old"
        assert storage._stamp_baseline["embedding_model"] == "model-new"
        assert _changed(storage) is False

    async def test_a_failed_stamp_read_undoes_the_adopted_policy(self, tmp_path):
        db_path = tmp_path / "empty.db"
        seed = _backend(db_path, NEW)
        await seed.initialize()
        await seed.close()
        storage = _backend(db_path, OLD)
        await storage.initialize()
        try:
            before = await storage.read_embedding_stamp_fresh()

            def fail(_db):
                raise sqlite3.OperationalError("disk I/O error")

            storage._read_stamp_rows = fail  # type: ignore[method-assign]
            with pytest.raises(sqlite3.OperationalError):
                storage.confirm_embedding_stamp(before, adopt_policy="ollama:adopted")
            del storage._read_stamp_rows

            assert await storage.read_embedding_stamp_fresh() == before
            assert storage._embedding_policy_fingerprint == OLD.policy_fingerprint
            assert storage._stamp_baseline["embedding_policy_fingerprint"] == (
                NEW.policy_fingerprint
            )
        finally:
            await storage.close()

    @from_open
    async def test_a_failed_commit_publishes_no_baseline(self, opened):
        """The baseline is this backend's stamp only once the reset is durable."""
        _, storage = opened
        before = await storage.read_embedding_stamp_fresh()
        real = storage._get_db
        storage._get_db = lambda: _CommitFails(real())  # type: ignore[method-assign]
        with pytest.raises(sqlite3.OperationalError):
            await storage.reset_embedding_meta(
                dimension=THIRD.dimension,
                provider=THIRD.provider,
                model=THIRD.model,
                policy_fingerprint=THIRD.policy_fingerprint,
            )
        del storage._get_db

        assert await storage.read_embedding_stamp_fresh() == before
        assert storage._stamp_baseline["embedding_model"] == "model-new"
        assert storage._embedding_model == "model-old"

    async def test_a_failed_commit_publishes_no_adopted_policy(self, tmp_path):
        db_path = tmp_path / "empty.db"
        seed = _backend(db_path, NEW)
        await seed.initialize()
        await seed.close()
        storage = _backend(db_path, OLD)
        await storage.initialize()
        try:
            before = await storage.read_embedding_stamp_fresh()
            real = storage._get_db
            storage._get_db = lambda: _CommitFails(real())  # type: ignore[method-assign]
            with pytest.raises(sqlite3.OperationalError):
                storage.confirm_embedding_stamp(before, adopt_policy="ollama:adopted")
            del storage._get_db

            assert await storage.read_embedding_stamp_fresh() == before
            assert storage._stamp_baseline["embedding_policy_fingerprint"] == (
                NEW.policy_fingerprint
            )
            assert storage._embedding_policy_fingerprint == OLD.policy_fingerprint
        finally:
            await storage.close()

    async def test_a_second_initialize_reports_only_that_open(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, _identity("model-old", policy="ollama:other"))
        await _refused_write(storage)
        assert storage.embedding_mismatch["policy_mismatch"] is True

        await storage.close()
        _peer_switches(db_path, OLD)
        await storage.initialize()
        assert storage.embedding_mismatch is None

        await storage.close()
        _peer_switches(db_path, NEW)
        await storage.initialize()
        assert _changed(storage) is False
        assert storage._stamp_baseline["embedding_model"] == "model-new"

    async def test_a_probe_after_the_refusal_still_reports_the_change(self, opened):
        """A search can pass the pipeline's gate before the refusal and probe after it."""
        db_path, storage = opened
        _peer_switches(db_path, NEW)
        await _refused_write(storage)
        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(VEC, probe_identity=OLD)
        assert raised.value.mismatch["changed_while_open"] is True

    async def test_a_stamp_that_moves_during_the_open_is_a_change_to_a_search(
        self, tmp_path, monkeypatch
    ):
        """#4466: the open's stamp reads and baseline come from one snapshot.

        A switch that commits after that snapshot (still inside initialize())
        leaves both the mismatch record (None) and the baseline (OLD) agreeing,
        so both searches and refused writes see the change as changed_while_open.
        """
        import memtomem.storage.sqlite_backend as backend_mod
        from memtomem.storage.sqlite_meta import MetaManager

        db_path = tmp_path / "shared.db"
        await _seed(db_path, OLD)
        storage = _backend(db_path, OLD)
        seen_in_txn: list[bool] = []
        real_get_meta = MetaManager.get_meta

        def recording_get_meta(meta_self, key: str):
            if key == "embedding_provider" and meta_self is storage._meta:
                seen_in_txn.append(meta_self._get_db().in_transaction)
            return real_get_meta(meta_self, key)

        real_probe = backend_mod.probe_legacy_source_keys

        async def switch_after_stamp(db):
            _peer_switches(db_path, NEW)
            return await real_probe(db)

        monkeypatch.setattr(MetaManager, "get_meta", recording_get_meta)
        monkeypatch.setattr(backend_mod, "probe_legacy_source_keys", switch_after_stamp)
        await storage.initialize()
        try:
            assert seen_in_txn and all(seen_in_txn)
            assert storage.embedding_mismatch is None
            assert storage._stamp_baseline["embedding_model"] == "model-old"
            with pytest.raises(StaleQueryEmbeddingError) as raised:
                await storage.dense_search(VEC, probe_identity=OLD)
            assert raised.value.mismatch["changed_while_open"] is True
            refusal = await _refused_write(storage)
            assert RESTART in str(refusal)
            assert _changed(storage) is True
        finally:
            await storage.close()

    @from_open
    async def test_a_peer_resolving_mismatch_clears_record_on_accepted_write(self, opened):
        """#4466 sequence 1: once another process resets to match, an accepted write clears."""
        db_path, storage = opened
        assert storage.embedding_mismatch is not None
        assert storage.embedding_mismatch["stored"]["model"] == "model-new"

        _peer_switches(db_path, OLD)
        await storage.upsert_chunks([make_chunk("after peer reset", embedding=VEC, source="ok.md")])
        assert storage.embedding_mismatch is None
        assert storage._stamp_baseline["embedding_model"] == "model-old"

        # A subsequent move away from OLD is now seen against the updated baseline.
        _peer_switches(db_path, NEW)
        refusal = await _refused_write(storage)
        assert RESTART in str(refusal)
        assert _changed(storage) is True

    async def test_a_peer_resolving_dimension_mismatch_clears_and_updates_dimension(self, tmp_path):
        """#4466 sequence 1: resolving a dimension mismatch updates _dimension and writes vecs."""
        db_path = tmp_path / "dim-resolve.db"
        wide = _identity("model-new", dimension=DIM * 2)
        wide_seed = _backend(db_path, wide)
        await wide_seed.initialize()
        await wide_seed.upsert_chunks(
            [make_chunk("wide note", embedding=[1.0] + [0.0] * (DIM * 2 - 1), source="w.md")]
        )
        await wide_seed.close()
        storage = _backend(db_path, OLD)
        await storage.initialize()
        try:
            mismatch = storage.embedding_mismatch
            assert mismatch is not None and mismatch["dimension_mismatch"] is True
            assert mismatch["stored"]["dimension"] == DIM * 2
            assert mismatch["configured"]["dimension"] == DIM

            _peer_switches(db_path, OLD)
            await storage.upsert_chunks([make_chunk("narrow ok", embedding=VEC, source="ok.md")])
            assert storage.embedding_mismatch is None
            assert storage._dimension == DIM
            assert storage._configured_dimension == DIM
            assert storage._has_vec_table is True
            assert (await storage.read_embedding_stamp_fresh())["vectors"] == 2
        finally:
            await storage.close()

    async def test_a_second_refusal_takes_the_whole_stored_side_from_that_stamp(self, opened):
        """#4466 sequence 2: consecutive refusals never mix fields from two stamps."""
        db_path, storage = opened
        assert storage.embedding_mismatch is None

        # Refusal 1: model + policy + dimension all differ.
        _peer_switches(
            db_path,
            _identity("model-new", dimension=DIM * 2, policy="ollama:v2"),
            embedding_max_sequence_tokens="512",
        )
        await _refused_write(storage)
        first = storage.embedding_mismatch
        assert first is not None
        assert (
            first["dimension_mismatch"],
            first["model_mismatch"],
            first["policy_mismatch"],
        ) == (True, True, True)
        assert first["stored"] == {
            "dimension": DIM * 2,
            "provider": "ollama",
            "model": "model-new",
            "policy_fingerprint": "ollama:v2",
            "max_sequence_tokens": 512,
        }

        # Refusal 2: dimension and model now match OLD; only policy differs.
        _peer_switches(
            db_path,
            _identity("model-old", dimension=DIM, policy="ollama:v3"),
            embedding_max_sequence_tokens="256",
        )
        await _refused_write(storage)
        second = storage.embedding_mismatch
        assert second is not None
        assert (
            second["dimension_mismatch"],
            second["model_mismatch"],
            second["policy_mismatch"],
        ) == (False, False, True)
        assert second["stored"] == {
            "dimension": DIM,
            "provider": "ollama",
            "model": "model-old",
            "policy_fingerprint": "ollama:v3",
            "max_sequence_tokens": 256,
        }
        assert second["configured"] == {
            "dimension": DIM,
            "provider": "ollama",
            "model": "model-old",
            "policy_fingerprint": OLD.policy_fingerprint,
            "max_sequence_tokens": 0,
        }
        assert second["changed_while_open"] is True

    async def test_a_dimension_mismatch_at_open_keeps_configured_dimension_across_refusals(
        self, tmp_path
    ):
        """#4466: configured dimension survives a dimension-matching model refusal."""
        db_path = tmp_path / "cfg-dim.db"
        wide = _identity("model-new", dimension=DIM * 2)
        wide_seed = _backend(db_path, wide)
        await wide_seed.initialize()
        await wide_seed.upsert_chunks(
            [make_chunk("wide note", embedding=[1.0] + [0.0] * (DIM * 2 - 1), source="w.md")]
        )
        await wide_seed.close()
        storage = _backend(db_path, OLD)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch["dimension_mismatch"] is True
            # Peer moves to configured dimension (DIM) with a different model and matching policy.
            _peer_switches(
                db_path,
                _identity("model-third", dimension=DIM, policy=OLD.policy_fingerprint),
                embedding_max_sequence_tokens="128",
            )
            await _refused_write(storage)
            mismatch = storage.embedding_mismatch
            assert mismatch is not None
            assert (
                mismatch["dimension_mismatch"],
                mismatch["model_mismatch"],
                mismatch["policy_mismatch"],
            ) == (False, True, False)
            assert mismatch["stored"] == {
                "dimension": DIM,
                "provider": "ollama",
                "model": "model-third",
                "policy_fingerprint": OLD.policy_fingerprint,
                "max_sequence_tokens": 128,
            }
            assert mismatch["configured"]["dimension"] == DIM
            assert mismatch["changed_while_open"] is True
        finally:
            await storage.close()

    async def test_a_deleted_policy_row_never_clears_a_policy_mismatch_or_echoes_configured(
        self, opened
    ):
        """#4466: absent rows neither clear an active mismatch nor echo the prior stamp."""
        import sqlite3

        db_path, storage = opened
        # Refusal 1: policy mismatch against ollama:v2.
        _peer_switches(
            db_path,
            _identity("model-old", policy="ollama:v2"),
            embedding_max_sequence_tokens="512",
        )
        await _refused_write(storage)
        assert storage.embedding_mismatch["policy_mismatch"] is True

        # Deleting the policy row leaves the mismatch active on the next write.
        with sqlite3.connect(db_path) as db:
            db.execute("DELETE FROM _memtomem_meta WHERE key='embedding_policy_fingerprint'")
        await storage.upsert_chunks([make_chunk("still active", embedding=VEC, source="keep.md")])
        assert storage.embedding_mismatch is not None
        assert storage.embedding_mismatch["policy_mismatch"] is True

        # Refusal 2 with a missing policy row reports policy and cap as None.
        _peer_switches(db_path, NEW, embedding_max_sequence_tokens="512")
        with sqlite3.connect(db_path) as db:
            db.execute("DELETE FROM _memtomem_meta WHERE key='embedding_policy_fingerprint'")
        await _refused_write(storage)
        mismatch = storage.embedding_mismatch
        assert mismatch is not None
        assert mismatch["model_mismatch"] is True
        assert mismatch["policy_mismatch"] is False
        assert mismatch["stored"]["policy_fingerprint"] is None
        assert mismatch["stored"]["max_sequence_tokens"] is None

    @from_open
    async def test_a_probe_under_a_mismatch_from_open_reports_no_change(self, opened):
        _, storage = opened
        with pytest.raises(StaleQueryEmbeddingError) as raised:
            await storage.dense_search(VEC, probe_identity=OLD)
        assert raised.value.mismatch["changed_while_open"] is False

    async def test_a_search_overtaken_by_the_refusal_says_restart(self, opened):
        """The search passes the pipeline's gate, then a write is refused, then it probes."""
        db_path, storage = opened

        class _Embedder:
            dimension = DIM

            def __init__(self) -> None:
                bind_embedding_identity(self, OLD)

            async def embed_query(self, _query):
                _peer_switches(db_path, NEW)
                await _refused_write(storage)
                return VEC

            async def embed_texts(self, texts, **_kwargs):
                return [VEC for _ in texts]

        pipeline = SearchPipeline(
            storage=storage,
            embedder=_Embedder(),
            config=SearchConfig(),
            mmr_config=MMRConfig(),
            session_summary_config=SessionSummaryConfig(),
        )
        assert storage.embedding_mismatch is None, "the gate sees no mismatch"
        _, stats = await pipeline.search("alpha note", top_k=5)

        assert stats.dense_suppressed_mismatch is True
        assert stats.mismatch_detail["changed_while_open"] is True
        assert dense_degraded_hint(stats.mismatch_detail) == CHANGED["search"]

    async def test_the_refusal_names_no_reset_when_the_stamp_changed(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, NEW)
        assert str(await _refused_write(storage)) == (
            "The stored embedding identity or policy differs from the one this process "
            f"embeds with, so its vectors were not written. To fix it, {RESTART}."
        )

    @from_open
    async def test_the_refusal_under_a_mismatch_from_open_is_unchanged(self, opened):
        _, storage = opened
        assert str(await _refused_write(storage)) == (
            "The stored embedding identity or policy differs from the one this process "
            "embeds with, so its vectors were not written. Run 'mm embedding-reset' (CLI) "
            "or mem_embedding_reset (MCP) to see the stored and configured settings "
            "and the recovery options."
        )


# ---------------------------------------------------------------------------
# The texts, on a server brought to each state through the real startup path.
# ---------------------------------------------------------------------------


class _StubCtx:
    def __init__(self, app: AppContext) -> None:
        class _RC:
            pass

        self.request_context = _RC()
        self.request_context.lifespan_context = app


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    for name in [k for k in os.environ if k.startswith("MEMTOMEM_")]:
        monkeypatch.delenv(name, raising=False)
    set_home(monkeypatch, tmp_path)
    root = tmp_path / ".memtomem"
    root.mkdir()
    (root / "config.json").write_text(
        json.dumps({"embedding": {"provider": "ollama", "model": "model-old", "dimension": DIM}}),
        encoding="utf-8",
    )
    return tmp_path


def _line(text: str, prefix: str) -> str:
    (line,) = [ln for ln in text.splitlines() if ln.startswith(prefix)]
    return line


def _embedding_warning(report: str) -> dict[str, str]:
    """The embedding warning of a ``mem_status`` report, one entry per key."""
    lines = report.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("- kind:       embedding_"))
    entry: dict[str, str] = {}
    for ln in [lines[start][2:], *lines[start + 1 :]]:
        if ln.startswith("- ") or not ln.strip():
            break
        key, _, value = ln.strip().partition(":")
        entry[key] = value.strip()
    return entry


async def _texts(comp, tmp_path: Path) -> dict[str, object]:
    app = AppContext.from_components(comp)
    ctx = _StubCtx(app)
    stats = await mem_stats(ctx=ctx)  # type: ignore[arg-type]
    report = await mem_status(ctx=ctx)  # type: ignore[arg-type]
    reset_status = await mem_embedding_reset(mode="status", ctx=ctx)  # type: ignore[arg-type]
    note = tmp_path / "note.md"
    note.write_text("# Note\n\nBody.\n", encoding="utf-8")
    indexed = await comp.index_engine.index_file(note)
    app.config.health_watchdog.enabled = True
    watchdog = await mem_watchdog(ctx=ctx)  # type: ignore[arg-type]
    _, search_stats = await comp.search_pipeline.search("alpha note")
    mismatch = comp.storage.embedding_mismatch
    return {
        "blocked": _check_embedding_mismatch(app),
        "hint": _dim_mismatch_hint(app),
        "stats": _line(stats, "- Embedding: DEGRADED"),
        "status": _embedding_warning(report),
        "reset_status": reset_status.split("Warning: Mismatch detected!\n", 1)[1],
        "index": list(indexed.errors),
        "watchdog": watchdog,
        "search": dense_degraded_hint(search_stats.mismatch_detail),
        "similar": _similar_mismatch_detail(mismatch),
    }


HEADER = (
    "Embedding mismatch detected — indexing blocked.\n"
    "  DB stored:  ollama/model-new (8d)\n"
    "  Config:     ollama/model-old (8d)\n"
)
SIDES = "DB stored ollama/model-new (8d), config uses ollama/model-old (8d)"
COST = (
    "Reset drops 3 vector row(s); 3 chunk(s) stay but need `mm index --force <path>` to re-embed."
)
WARNING = {
    "kind": "embedding_dim_mismatch",
    "stored": "ollama/model-new (8d)",
    "configured": "ollama/model-old (8d)",
    "chunks": "3",
    "vectors": "3",
    "detail": COST,
    "doc": "docs/guides/configuration.md#reset-flow",
}

#: Every text for a mismatch that appeared under the running server.
CHANGED = {
    "blocked": (
        f"{HEADER}To fix it, {RESTART}.\n"
        "See docs/guides/configuration.md#reset-flow for the full flow."
    ),
    "hint": (
        f"Note: embedding settings mismatch — {SIDES}. Semantic search falls back to BM25 "
        f"until resolved. Fix: {RESTART} (see docs/guides/configuration.md#reset-flow)."
    ),
    "stats": (
        "- Embedding: DEGRADED — stored ollama/model-new (8d) vs configured "
        f"ollama/model-old (8d). To repair, {RESTART}."
    ),
    "status": {**WARNING, "fix": RESTART},
    "reset_status": f"  To fix it, {RESTART}.",
    "index": [
        "Embedding configuration differs from stored vectors; indexing is disabled. "
        f"To fix it, {RESTART}."
    ],
    "watchdog": f"Health watchdog is enabled but not running. To recover, {RESTART}.",
    "search": (
        "dense retrieval did not contribute to this query — another process changed the "
        f"store's embedding settings while this one was running: {SIDES}. Fix: check that "
        "the configuration names the stored model, then restart this process."
    ),
    "similar": _SIMILAR_STALE_DETAIL,
}

#: The same texts for a mismatch found at startup, as 06208c77 printed them.
FROM_OPEN = {
    "blocked": (
        f"{HEADER}Run 'mm embedding-reset --mode apply-current' (CLI) or "
        'mem_embedding_reset(mode="apply_current") (MCP) to reset DB.\n'
        "See docs/guides/configuration.md#reset-flow for the full flow."
    ),
    "hint": (
        f"Note: embedding dimension mismatch — {SIDES}. Semantic search falls back to BM25 "
        "until resolved. Fix: `uv run mm embedding-reset --mode apply-current` "
        "(see docs/guides/configuration.md#reset-flow)."
    ),
    "stats": (
        "- Embedding: DEGRADED — stored ollama/model-new (8d) vs configured "
        'ollama/model-old (8d). Run mem_embedding_reset(mode="apply_current") to repair.'
    ),
    "status": {**WARNING, "fix": "uv run mm embedding-reset --mode apply-current"},
    "reset_status": (
        '  -> "apply_current": reset DB to config (destructive, re-index needed)\n'
        f"     {COST}\n"
        '  -> "revert_to_stored": switch embedder to match DB (non-destructive)'
    ),
    "index": [
        "Embedding configuration differs from stored vectors; indexing is disabled. "
        "Run 'mm embedding-reset --mode apply-current', then 'mm index --force <path>' "
        "(or mem_index(force=true))."
    ],
    "watchdog": (
        "Health watchdog is enabled but suppressed: the server started in degraded "
        'embedding mode. Run mem_embedding_reset(mode="revert_to_stored"), which keeps the '
        'vectors, or mem_embedding_reset(mode="apply_current"), which deletes all vectors, '
        "to recover — the watchdog starts as part of that recovery."
    ),
    "search": (
        "dense retrieval did not contribute to this query — the stored embeddings do not "
        f"match the configured embedding policy: {SIDES}. Fix: run `mm embedding-reset` "
        '(CLI) or mem_embedding_reset(mode="status") (MCP) for the reset options '
        "(docs/guides/configuration.md#reset-flow)."
    ),
    "similar": (
        "This chunk has no stored vector, and the configured embedding model does not "
        "match the stored index, so similar chunks cannot be computed. Run "
        "'mm embedding-reset' to compare them, then either return to the stored model or "
        "run 'mm embedding-reset --mode apply-current' followed by 'mm index --force <path>'."
    ),
}


class TestTexts:
    async def test_a_stamp_that_changed_under_the_server(self, home):
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, OLD)
        comp = await create_components()
        try:
            assert comp.storage.embedding_mismatch is None
            _peer_switches(db_path, NEW)
            await _refused_write(comp.storage)
            texts = await _texts(comp, home)
        finally:
            await close_components(comp)

        assert texts == CHANGED
        for key, text in texts.items():
            assert "apply" not in json.dumps(text), key

    async def test_a_mismatch_found_at_startup_reads_as_before(self, home):
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, NEW)
        comp = await create_components()
        try:
            texts = await _texts(comp, home)
        finally:
            await close_components(comp)

        assert texts == FROM_OPEN

    async def test_the_restart_comes_before_a_missing_setting(self, home):
        """A server configured without a model, on a store that then changed."""
        (home / ".memtomem" / "config.json").write_text(
            json.dumps({"embedding": {"provider": "ollama", "model": "", "dimension": DIM}}),
            encoding="utf-8",
        )
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, OLD)
        comp = await create_components()
        try:
            from_open = comp.storage.embedding_mismatch
            assert from_open["changed_while_open"] is False
            assert "set embedding.model" in embedding_mismatch_config_fix(from_open)

            _peer_switches(db_path, NEW)
            await _refused_write(comp.storage)
            assert embedding_mismatch_config_fix(comp.storage.embedding_mismatch) == RESTART
        finally:
            await close_components(comp)

    @pytest.mark.parametrize("config", ["usable", "incomplete", "rejected"])
    @pytest.mark.parametrize("filled", [True, False], ids=["filled", "empty"])
    async def test_the_status_report_lists_no_option(self, home, config, filled):
        root = home / ".memtomem"
        if config == "incomplete":
            (root / "config.json").write_text(
                json.dumps({"embedding": {"provider": "ollama", "model": "", "dimension": DIM}}),
                encoding="utf-8",
            )
        if config == "rejected":
            (root / "config.d").mkdir()
            (root / "config.d" / "20.json").write_text('{"embedding": "invalid"}', encoding="utf-8")
        db_path = root / "memtomem.db"
        if filled:
            await _seed(db_path, OLD)
        else:
            seed = _backend(db_path, OLD)
            await seed.initialize()
            await seed.close()
        comp = await create_components()
        try:
            _peer_switches(db_path, NEW)
            await _refused_write(comp.storage)
            ctx = _StubCtx(AppContext.from_components(comp))
            report = await mem_embedding_reset(mode="status", ctx=ctx)  # type: ignore[arg-type]
        finally:
            await close_components(comp)

        head, _, tail = report.partition("Warning: Mismatch detected!\n")
        assert tail == f"  To fix it, {RESTART}."
        # What the report says about the configuration itself is still there.
        expected = {
            "usable": None,
            "incomplete": "Configured embedding identity is incomplete!",
            "rejected": "Part of the config could not be used!",
        }[config]
        assert expected is None or expected in head


class TestCachedNotice:
    async def test_a_notice_cached_before_the_change_is_not_replayed(self, home):
        """The cache holds the reset notice of a mismatch found at startup."""
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, NEW)
        comp = await create_components()
        try:
            search = comp.search_pipeline.search
            _, first = await search("alpha note")
            _, again = await search("alpha note")
            assert (first.cache_hit, again.cache_hit) == (False, True)
            assert dense_degraded_hint(again.mismatch_detail) == FROM_OPEN["search"]

            _peer_switches(db_path, THIRD)
            await _refused_write(comp.storage)

            _, after = await search("alpha note")
            assert after.cache_hit is False
            assert after.mismatch_detail["changed_while_open"] is True
            assert "restart this process" in dense_degraded_hint(after.mismatch_detail)

            _, replay = await search("alpha note")
            assert replay.cache_hit is True
            assert replay.mismatch_detail["changed_while_open"] is True
        finally:
            await close_components(comp)


# ---------------------------------------------------------------------------
# Every reader of the record is accounted for.
# ---------------------------------------------------------------------------

#: How each function that reads ``embedding_mismatch`` treats a stamp that
#: changed under the process. A name in the second column must appear in the
#: function: the helper that returns the restart clause, the key itself, or the
#: function the record is handed to.
READERS: dict[str, tuple[str, str | None]] = {
    # Ask the helper before naming a reset.
    "indexing/engine.py::IndexEngine._index_file": ("asks", "embedding_mismatch_config_fix"),
    "server/helpers.py::_check_embedding_mismatch": ("asks", "embedding_mismatch_config_fix"),
    "server/helpers.py::_dim_mismatch_hint": ("asks", "embedding_mismatch_config_fix"),
    "server/tools/status_config.py::mem_stats": ("asks", "embedding_mismatch_config_fix"),
    "server/tools/status_config.py::collect_status_report": (
        "asks",
        "embedding_mismatch_config_fix",
    ),
    # Read the key themselves, or carry it to whoever renders the notice.
    "server/tools/status_config.py::mem_embedding_reset": ("key", "changed_while_open"),
    "server/tools/watchdog.py::mem_watchdog": ("key", "changed_while_open"),
    "search/pipeline.py::SearchPipeline.search": ("key", "changed_while_open"),
    "storage/sqlite_backend.py::SqliteBackend._stale_probe_error": ("key", "changed_while_open"),
    "web/routes/system_config.py::get_embedding_status": ("key", "changed_while_open"),
    # Hand the record to a function above or to one that reads the key.
    "server/helpers.py::_announce_dim_mismatch_once": ("hands", "_dim_mismatch_hint"),
    "server/tools/conflict.py::mem_conflict_check": ("hands", "dense_degraded_hint"),
    "web/routes/chunks.py::similar_chunks": ("hands", "_similar_mismatch_detail"),
    # One-shot commands: they open the store themselves, so what they report was
    # there at open.
    "cli/embedding_cmd.py::_run_initialized": ("opens", None),
    "cli/init_cmd.py::_check_embedding_mismatch": ("opens", None),
    "cli/setup_cmd.py::_seed_store._read": ("opens", None),
    # Print no remedy: a gate, a flag, or the startup snapshot.
    "quality/state.py::nondeterministic_stages": ("silent", None),
    "runtime/components.py::create_components": ("silent", None),
    # Duplicate removal stops before rewriting the source and suggests no reset.
    "server/tools/dedup_decay.py::_check_pair": ("silent", None),
    "web/routes/system.py::get_bootstrap_state": ("silent", None),
    # The revert acts on the record; its refusals are tracked in #4467.
    "server/tools/status_config.py::_revert_to_stored_locked": ("revert", None),
}


def _readers() -> dict[str, str]:
    """``path::qualified.name`` -> source, for each function reading the record."""
    root = Path(memtomem.__file__).parent
    found: dict[str, str] = {}

    def reads(node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute) and node.attr == "embedding_mismatch":
            return True
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "embedding_mismatch"
        )

    def visit(node: ast.AST, stack: list[str], owner: ast.AST | None, key: str, text: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(child, [*stack, child.name], child, key, text)
                continue
            if reads(child):
                name = ".".join(stack) or "<module>"
                segment = ast.get_source_segment(text, owner) if owner is not None else text
                found[f"{key}::{name}"] = segment or ""
            visit(child, stack, owner, key, text)

    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        visit(ast.parse(text), [], None, path.relative_to(root).as_posix(), text)
    return found


def test_every_reader_of_the_record_is_classified():
    found = _readers()
    # The property's own definition is not a reader.
    found.pop("storage/sqlite_backend.py::SqliteBackend.embedding_mismatch", None)
    assert sorted(found) == sorted(READERS)
    for name, (_kind, needs) in READERS.items():
        assert needs is None or needs in found[name], name


# ---------------------------------------------------------------------------
# #4465: ``apply_current`` / ``reset_embedding_meta`` refuses from a stale process.
# ---------------------------------------------------------------------------


class TestStaleProcessResetRefusal:
    @pytest.mark.parametrize("recorded", [False, True], ids=["search-only", "after-refused-write"])
    async def test_apply_current_refuses_after_another_process_switched(self, home, recorded: bool):
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, OLD)
        comp = await create_components()
        try:
            app = AppContext.from_components(comp)
            ctx = _StubCtx(app)
            _peer_switches(db_path, NEW)
            if recorded:
                await _refused_write(comp.storage)
            else:
                # A process that only searches has no mismatch recorded on the backend.
                comp.search_pipeline._embedder.embed_query = AsyncMock(return_value=VEC)
                assert comp.storage.embedding_mismatch is None
                _, stats = await comp.search_pipeline.search("alpha note")
                assert stats.dense_suppressed_mismatch is True
                assert comp.storage.embedding_mismatch is None

            before = await comp.storage.read_embedding_stamp_fresh()
            assert (before["model"], before["vectors"]) == ("model-new", 3)

            out = await mem_embedding_reset(mode="apply_current", ctx=ctx)  # type: ignore[arg-type]

            assert out.startswith("Error: ")
            assert "nothing was changed" in out
            assert RESTART in out
            assert await comp.storage.read_embedding_stamp_fresh() == before
        finally:
            await close_components(comp)

    async def test_apply_current_refuses_when_open_mismatch_later_moved(self, home):
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, NEW)
        comp = await create_components()
        try:
            assert comp.storage.embedding_mismatch is not None
            assert comp.storage.embedding_mismatch["changed_while_open"] is False
            _peer_switches(db_path, THIRD)
            before = await comp.storage.read_embedding_stamp_fresh()

            ctx = _StubCtx(AppContext.from_components(comp))
            out = await mem_embedding_reset(mode="apply_current", ctx=ctx)  # type: ignore[arg-type]

            assert out.startswith("Error: ")
            assert RESTART in out
            assert await comp.storage.read_embedding_stamp_fresh() == before
        finally:
            await close_components(comp)

    async def test_apply_current_succeeds_for_open_mismatch_when_stamp_unchanged(self, home):
        db_path = home / ".memtomem" / "memtomem.db"
        await _seed(db_path, NEW)
        comp = await create_components()
        try:
            ctx = _StubCtx(AppContext.from_components(comp))
            out = await mem_embedding_reset(mode="apply_current", ctx=ctx)  # type: ignore[arg-type]

            assert not out.startswith("Error:")
            after = await comp.storage.read_embedding_stamp_fresh()
            assert (after["model"], after["vectors"]) == ("model-old", 0)
        finally:
            await close_components(comp)

    async def test_reset_embedding_meta_refuses_and_leaves_backend_state_intact(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, NEW)
        before = await storage.read_embedding_stamp_fresh()

        with pytest.raises(EmbeddingPolicyChangedError) as raised:
            await storage.reset_embedding_meta(
                dimension=OLD.dimension,
                provider=OLD.provider,
                model=OLD.model,
                policy_fingerprint=OLD.policy_fingerprint,
            )

        assert raised.value.public_message == str(raised.value)
        assert RESTART in str(raised.value)
        assert await storage.read_embedding_stamp_fresh() == before
        assert storage._get_db().in_transaction is False
        assert storage._stamp_baseline["embedding_model"] == "model-old"

    async def test_reset_embedding_meta_refuses_even_after_reverting_back_to_baseline(self, opened):
        db_path, storage = opened
        _peer_switches(db_path, NEW)
        await _refused_write(storage)
        _peer_switches(db_path, OLD)
        before = await storage.read_embedding_stamp_fresh()

        with pytest.raises(EmbeddingPolicyChangedError):
            await storage.reset_embedding_meta(
                dimension=OLD.dimension,
                provider=OLD.provider,
                model=OLD.model,
                policy_fingerprint=OLD.policy_fingerprint,
            )

        assert await storage.read_embedding_stamp_fresh() == before

    def test_cli_embedding_reset_refuses_if_stamp_changed_during_prompt(self, home, monkeypatch):
        import asyncio

        import click
        from click.testing import CliRunner

        from memtomem.cli import cli

        db_path = home / ".memtomem" / "memtomem.db"
        asyncio.run(_seed(db_path, NEW))

        def confirm_after_peer_switch(*_args, **_kwargs) -> bool:
            _peer_switches(db_path, THIRD)
            return True

        monkeypatch.setattr(click, "confirm", confirm_after_peer_switch)
        result = CliRunner().invoke(cli, ["embedding-reset", "--mode", "apply-current"])

        assert result.exit_code == 1
        assert "nothing was changed" in result.output
        assert RESTART in result.output

        async def _read_stamp():
            checker = _backend(db_path, OLD)
            await checker.initialize()
            try:
                return await checker.read_embedding_stamp_fresh()
            finally:
                await checker.close()

        stamp = asyncio.run(_read_stamp())
        assert (stamp["model"], stamp["vectors"]) == ("model-third", 3)
