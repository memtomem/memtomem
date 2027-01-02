"""Regressions for the PR #2383 review round.

Each test pins a behaviour the first cut of the E5 CPU profile got wrong. They
are grouped by the surface they defend rather than by finding, so a future edit
that re-breaks one fails next to the code it broke.
"""

import asyncio
import hashlib
import json
import platform
import re
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from memtomem.config import EmbeddingConfig, IndexingConfig, Mem2MemConfig
from memtomem.embedding.onnx import OnnxEmbedder
from memtomem.errors import EmbeddingError
from memtomem.indexing import source_receipt
from memtomem.indexing.watcher import _STOP_SENTINEL, FileWatcher
from memtomem.storage.sqlite_helpers import norm_path


# ASCII inputs shorter than the cap skip the exact preflight entirely (a
# byte-level tokenizer cannot exceed one token per ASCII byte), so an oversized
# case has to be non-ASCII to reach the truncation branch at all.
_LONG_INPUT = "한국어 검증 " * 200


class _FakeEncoding:
    """Mirrors the tokenizers Encoding shape the preflight actually reads."""

    def __init__(self, *, truncated: bool) -> None:
        self.overflowing = [object()] if truncated else []


class _AlwaysTruncatingTokenizer:
    def __init__(self) -> None:
        self.truncation = {"max_length": 512}
        self.encode_calls: list[str] = []

    def enable_truncation(self, **kwargs) -> None:
        self.truncation.update(kwargs)

    def encode(self, text):
        self.encode_calls.append(text)
        return _FakeEncoding(truncated=True)

    def encode_batch(self, texts):
        return [_FakeEncoding(truncated=True) for _ in texts]


def _fake_embedding_model(vectors: list[list[float]]) -> MagicMock:
    import numpy as np

    model = MagicMock()
    model.embed.side_effect = lambda texts, batch_size=None: iter(
        np.array(v) for v in vectors[: len(texts)]
    )
    return model


# --------------------------------------------------------------------------
# Execution provider — FP32 must not lose an existing GPU install
# --------------------------------------------------------------------------


def _capture_text_embedding_kwargs(monkeypatch, config: EmbeddingConfig) -> dict:
    """Load a model with fastembed's entry point replaced; return its kwargs.

    Only ``fastembed.TextEmbedding`` is swapped, not the ``fastembed`` module:
    the quantized branch imports ``fastembed.common.model_description``, which
    a whole-module stub would break.
    """
    captured: dict = {}

    class _FakeTextEmbedding:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        @staticmethod
        def list_supported_models():
            return [{"model": "intfloat/multilingual-e5-small"}, {"model": "BAAI/bge-m3"}]

        @staticmethod
        def add_custom_model(**_kwargs):
            return None

    import memtomem.embedding.onnx as onnx_module

    monkeypatch.setattr("fastembed.TextEmbedding", _FakeTextEmbedding)
    monkeypatch.setattr(onnx_module, "_register_custom_models_if_needed", lambda: None)
    monkeypatch.setattr(onnx_module, "_verify_cpu_mem_arena", lambda *_a, **_k: None)
    monkeypatch.setattr(
        onnx_module,
        "_configure_tokenizer_limit",
        lambda _model, limit: (_AlwaysTruncatingTokenizer(), limit or 512),
    )
    OnnxEmbedder(config)._get_model()
    return captured


def test_fp32_leaves_provider_selection_to_fastembed(monkeypatch):
    """FP32 must not pin CPU.

    fastembed only reaches its ``cuda == Device.AUTO and cuda_available``
    branch when ``providers`` is None, so passing one unconditionally silently
    demotes an existing onnxruntime-gpu install to CPU with no warning.
    """
    captured = _capture_text_embedding_kwargs(
        monkeypatch, EmbeddingConfig(provider="onnx", model="bge-m3", dimension=1024)
    )
    assert "providers" not in captured


def test_quantized_variant_pins_cpu_provider(monkeypatch, tmp_path):
    """INT8 artifacts are architecture-gated, so they must stay on CPU."""
    variant = "int8-arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "int8-avx2"
    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "model.onnx").write_bytes(b"weights")
    (artifact / "tokenizer.json").write_bytes(b"tokenizer")
    (artifact / "manifest.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "model": "BAAI/bge-m3",
                "variant": variant,
                "precision": "int8",
                "files": {
                    "model.onnx": hashlib.sha256(b"weights").hexdigest(),
                    "tokenizer.json": hashlib.sha256(b"tokenizer").hexdigest(),
                },
            }
        )
    )
    captured = _capture_text_embedding_kwargs(
        monkeypatch,
        EmbeddingConfig(
            provider="onnx",
            model="bge-m3",
            dimension=1024,
            onnx_variant=variant,
            onnx_artifact_path=str(artifact),
        ),
    )
    assert captured["providers"] == ["CPUExecutionProvider"]


# --------------------------------------------------------------------------
# Truncation policy is directional
# --------------------------------------------------------------------------


def _oversized_embedder(monkeypatch) -> OnnxEmbedder:
    embedder = OnnxEmbedder(EmbeddingConfig(provider="onnx", model="bge-m3", dimension=1))
    model = _fake_embedding_model([[0.5]])
    embedder._model = model
    embedder._tokenizer = _AlwaysTruncatingTokenizer()
    embedder._active_max_sequence_tokens = 512
    monkeypatch.setattr(embedder, "_get_model", lambda: model)
    return embedder


def test_ingress_refuses_an_oversized_input(monkeypatch):
    embedder = _oversized_embedder(monkeypatch)
    with pytest.raises(EmbeddingError, match="exceeds 512 tokens"):
        embedder._embed_sync([_LONG_INPUT], refuse_truncation=True)


def test_query_side_truncates_instead_of_refusing(monkeypatch, caplog):
    """A query must degrade visibly, not disappear.

    Every query caller wraps embedding in a broad ``except`` that falls back to
    BM25-only, so raising here converts a truncation warning into an invisible
    loss of the dense leg.
    """
    embedder = _oversized_embedder(monkeypatch)
    with caplog.at_level("WARNING"):
        vectors = embedder._embed_sync([_LONG_INPUT], refuse_truncation=False)
    assert vectors == [[0.5]]
    assert "truncated 1 input" in caplog.text


def test_embed_sync_defaults_to_permitting_truncation(monkeypatch):
    """The refusal is opt-in, so a direct caller keeps the old behaviour."""
    embedder = _oversized_embedder(monkeypatch)
    assert embedder._embed_sync([_LONG_INPUT]) == [[0.5]]


@pytest.mark.anyio
async def test_embed_query_does_not_refuse_a_long_query(monkeypatch):
    embedder = _oversized_embedder(monkeypatch)
    monkeypatch.setattr("memtomem.embedding.onnx.is_e5", lambda _model: True)
    assert await embedder.embed_query(_LONG_INPUT) == [0.5]


@pytest.mark.anyio
async def test_embed_texts_still_refuses_a_long_passage(monkeypatch):
    embedder = _oversized_embedder(monkeypatch)
    monkeypatch.setattr("memtomem.embedding.onnx.is_e5", lambda _model: True)
    with pytest.raises(EmbeddingError):
        await embedder.embed_texts([_LONG_INPUT])


# --------------------------------------------------------------------------
# Profile un-apply keys on the model, not on the prefix's set-ness
# --------------------------------------------------------------------------


def test_env_set_prefix_does_not_keep_e5_budgets_under_bge(monkeypatch):
    """An operator-set prefix must not smuggle the E5 budget onto bge-m3.

    Gating the reset on ``chunk_input_prefix`` still looking generated let
    ``MEMTOMEM_INDEXING__CHUNK_INPUT_PREFIX="passage: "`` mark that one field
    *set*, skip the whole reset, and leave a 384/512 E5 budget in front of a
    1024-token BGE-M3 embedder whose checksum guard does not run for non-E5.
    """
    from memtomem.embedding.profiles import apply_e5_defaults

    monkeypatch.setenv("MEMTOMEM_INDEXING__CHUNK_INPUT_PREFIX", "passage: ")
    config = Mem2MemConfig(embedding=EmbeddingConfig(provider="onnx"))
    assert config.indexing.hard_max_chunk_tokens == 384  # E5 chosen by provider alone

    config.embedding.model = "bge-m3"
    config.embedding.dimension = 1024
    apply_e5_defaults(config)

    baseline = IndexingConfig()
    assert config.indexing.hard_max_chunk_tokens == baseline.hard_max_chunk_tokens
    assert config.indexing.chunk_model_tokens == baseline.chunk_model_tokens
    assert config.indexing.chunk_tokenizer_path == baseline.chunk_tokenizer_path
    # The explicitly-set field is the one thing that must survive.
    assert config.indexing.chunk_input_prefix == "passage: "


# --------------------------------------------------------------------------
# Receipt state: one statement, and no chunks_vec on a BM25-only database
# --------------------------------------------------------------------------

_CHUNKS_DDL = """CREATE TABLE chunks (
    id TEXT PRIMARY KEY, source_file TEXT, content TEXT, content_hash TEXT,
    heading_hierarchy TEXT, retrieval_context TEXT, namespace TEXT, tags TEXT,
    valid_from_unix INTEGER, valid_to_unix INTEGER, scope TEXT, project_root TEXT,
    start_line INTEGER, end_line INTEGER, chunk_type TEXT, language TEXT,
    source_read_only INTEGER, source_span_hash TEXT, redaction_count INTEGER,
    overlap_before INTEGER, overlap_after INTEGER, open_code_fence TEXT,
    section_start_line INTEGER
)"""


def _receipt_db(*, with_vec: bool) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(_CHUNKS_DDL)
    db.execute("CREATE TABLE chunks_fts (rowid INTEGER PRIMARY KEY, body TEXT)")
    if with_vec:
        db.execute("CREATE TABLE chunks_vec (rowid INTEGER PRIMARY KEY, v BLOB)")
    return db


def _insert_chunk(db: sqlite3.Connection, source: Path, chunk_id: str) -> int:
    cur = db.execute(
        "INSERT INTO chunks (id, source_file, content) VALUES (?, ?, ?)",
        (chunk_id, norm_path(source), "body"),
    )
    return int(cur.lastrowid)


def test_state_never_touches_chunks_vec_when_embeddings_are_off(tmp_path):
    """A BM25-only database has no ``chunks_vec`` at all (issue #298).

    SQLite resolves table names at prepare time, so a sub-select that is merely
    parameterized off still raises "no such table".
    """
    source = tmp_path / "a.md"
    db = _receipt_db(with_vec=False)
    rowid = _insert_chunk(db, source, "c1")
    db.execute("INSERT INTO chunks_fts (rowid, body) VALUES (?, 'body')", (rowid,))

    state = source_receipt.state(db, source, 0)
    assert state is not None and state[1] == 1


def test_state_refuses_a_row_missing_its_fts_shadow(tmp_path):
    source = tmp_path / "a.md"
    db = _receipt_db(with_vec=False)
    _insert_chunk(db, source, "c1")  # no chunks_fts row
    assert source_receipt.state(db, source, 0) is None


def test_state_refuses_a_row_missing_its_vector(tmp_path):
    source = tmp_path / "a.md"
    db = _receipt_db(with_vec=True)
    rowid = _insert_chunk(db, source, "c1")
    db.execute("INSERT INTO chunks_fts (rowid, body) VALUES (?, 'body')", (rowid,))
    assert source_receipt.state(db, source, 384) is None

    db.execute("INSERT INTO chunks_vec (rowid, v) VALUES (?, x'00')", (rowid,))
    assert source_receipt.state(db, source, 384) is not None


def test_state_hash_excludes_the_completeness_column(tmp_path):
    """Pin the chunk hash and metadata. The body and completeness flag are excluded."""
    source = tmp_path / "a.md"
    db = _receipt_db(with_vec=False)
    rowid = _insert_chunk(db, source, "c1")
    db.execute("INSERT INTO chunks_fts (rowid, body) VALUES (?, 'body')", (rowid,))
    state = source_receipt.state(db, source, 0)
    assert state is not None
    rows = db.execute(
        "SELECT rowid, id, content_hash, heading_hierarchy, retrieval_context,"
        " namespace, tags, valid_from_unix, valid_to_unix, scope, project_root, start_line,"
        " end_line, chunk_type, language, source_read_only, source_span_hash, redaction_count,"
        " overlap_before, overlap_after, open_code_fence, section_start_line"
        " FROM chunks WHERE source_file=? ORDER BY id",
        (norm_path(source),),
    ).fetchall()
    assert state[0] == source_receipt.digest([list(row) for row in rows])


@pytest.mark.anyio
@pytest.mark.parametrize("write", ["update", "replace", "move_back"])
async def test_receipt_refuses_new_spelling_of_same_chunk_hash(bm25_only_components, write):
    comp, directory = bm25_only_components
    source = directory / "coffee.md"
    source.write_text("Café", encoding="utf-8")
    assert not (await comp.index_engine.index_file(source)).errors
    key = norm_path(source)
    db = comp.storage._get_db()
    source_hash, policy = db.execute(
        "SELECT source_hash, policy FROM source_index_receipts WHERE source_file=?", (key,)
    ).fetchone()
    rowid, body = db.execute(
        "SELECT rowid, content FROM chunks WHERE source_file=?", (key,)
    ).fetchone()
    new_body = body.replace("é", "e\u0301")
    assert new_body != body

    # Upserts write the body even when only metadata changed. Keep that receipt.
    db.execute("UPDATE chunks SET content=content WHERE rowid=?", (rowid,))
    assert source_receipt.reusable(db, key, source_hash, policy, 0) == 1

    if write == "replace":
        # A replacement can reuse the certified rowid and every pinned field.
        db.execute("CREATE TEMP TABLE replacement AS SELECT * FROM chunks WHERE rowid=?", (rowid,))
        db.execute("UPDATE replacement SET content=?", (new_body,))
        columns = [row[1] for row in db.execute("PRAGMA table_info(chunks)")]
        db.execute(
            f"INSERT OR REPLACE INTO chunks (rowid, {', '.join(columns)}) SELECT ?, * FROM replacement",
            (rowid,),
        )
    elif write == "move_back":
        db.execute("UPDATE chunks SET source_file='elsewhere' WHERE rowid=?", (rowid,))
        db.execute("UPDATE chunks SET content=? WHERE rowid=?", (new_body, rowid))
        db.execute("UPDATE chunks SET source_file=? WHERE rowid=?", (key, rowid))
    else:
        db.execute("UPDATE chunks SET content=? WHERE rowid=?", (new_body, rowid))

    assert source_receipt.reusable(db, key, source_hash, policy, 0) is None


@pytest.mark.anyio
async def test_reusable_reads_receipt_and_state_in_one_snapshot(bm25_only_components, monkeypatch):
    """A concurrent NFC-equivalent edit between reads must not mix two snapshots (#4044)."""
    comp, directory = bm25_only_components
    source = directory / "coffee.md"
    source.write_text("Café", encoding="utf-8")
    assert not (await comp.index_engine.index_file(source)).errors
    key = norm_path(source)
    db = comp.storage._get_db()
    assert not db.in_transaction
    source_hash, policy = db.execute(
        "SELECT source_hash, policy FROM source_index_receipts WHERE source_file=?", (key,)
    ).fetchone()
    rowid, body = db.execute(
        "SELECT rowid, content FROM chunks WHERE source_file=?", (key,)
    ).fetchone()
    new_body = body.replace("é", "e\u0301")
    assert new_body != body

    observed: list[tuple[str, tuple[str, str, bool] | None]] = []
    real_state = source_receipt.state_as_stored

    def commit_between_reads(*args, **kwargs):
        if not observed:
            other = sqlite3.connect(comp.storage.db_path, timeout=10)
            try:
                other.execute("UPDATE chunks SET content=? WHERE rowid=?", (new_body, rowid))
                other.commit()
            finally:
                other.close()
            seen_body = db.execute("SELECT content FROM chunks WHERE rowid=?", (rowid,)).fetchone()[
                0
            ]
            seen_receipt = source_receipt.receipt_as_stored(db, key)
            observed.append((seen_body, seen_receipt))
        return real_state(*args, **kwargs)

    monkeypatch.setattr(source_receipt, "state_as_stored", commit_between_reads)

    interleaved = source_receipt.reusable(db, key, source_hash, policy, 0)
    assert len(observed) == 1
    assert observed[0][0] == body
    assert observed[0][1] is not None
    assert interleaved == 1
    assert not db.in_transaction

    assert source_receipt.reusable(db, key, source_hash, policy, 0) is None
    assert (
        db.execute("SELECT content FROM chunks WHERE rowid=?", (rowid,)).fetchone()[0] == new_body
    )


@pytest.mark.anyio
async def test_reusable_keeps_existing_caller_transaction_open(bm25_only_components):
    comp, directory = bm25_only_components
    source = directory / "coffee.md"
    source.write_text("Café", encoding="utf-8")
    assert not (await comp.index_engine.index_file(source)).errors
    key = norm_path(source)
    db = comp.storage._get_db()
    source_hash, policy = db.execute(
        "SELECT source_hash, policy FROM source_index_receipts WHERE source_file=?", (key,)
    ).fetchone()

    db.execute("BEGIN")
    try:
        assert source_receipt.reusable(db, key, source_hash, policy, 0) == 1
        assert db.in_transaction
    finally:
        db.rollback()


def test_content_hash_matches_plain_sha256():
    text = "본문 with unicode\n"
    assert source_receipt.content_hash(text) == hashlib.sha256(text.encode()).hexdigest()


# --------------------------------------------------------------------------
# Artifact manifest identity is a configuration error, not an OSError
# --------------------------------------------------------------------------


def test_variant_identity_reports_a_missing_manifest_as_config_error(tmp_path):
    from memtomem.embedding.profiles import variant_identity

    with pytest.raises(ValueError, match="unreadable"):
        variant_identity(str(tmp_path / "absent"))


def test_variant_identity_resolves_like_artifact_manifest(tmp_path):
    """Both helpers must name the same file for one configured path."""
    from memtomem.embedding.profiles import variant_identity

    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "manifest.json").write_text("{}")
    (tmp_path / "link").mkdir()
    indirect = tmp_path / "link" / ".." / "artifact"
    assert variant_identity(str(indirect)) == hashlib.sha256(b"{}").hexdigest()


# --------------------------------------------------------------------------
# Receipt policy carries code identity
# --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_upgrading_memtomem_invalidates_a_receipt(bm25_only_components, monkeypatch):
    """A chunker fix in a new release must reach an already-indexed source.

    A receipt hit returns before ``chunk_content`` runs, so without code
    identity in the policy an unchanged source would keep its old boundaries
    forever — where every pre-receipt index pass re-chunked and let
    ``compute_diff`` notice.
    """
    comp, directory = bm25_only_components
    source = directory / "upgrade.md"
    source.write_text("# Upgrade\n\nAn ordinary nonsecret memory.\n")
    assert not (await comp.index_engine.index_file(source)).errors

    chunker = Mock(wraps=comp.index_engine.chunk_content)
    monkeypatch.setattr(comp.index_engine, "chunk_content", chunker)
    # Same content, same config — only the shipped version moves.
    assert not (await comp.index_engine.index_file(source)).errors
    chunker.assert_not_called()

    monkeypatch.setattr("memtomem.indexing.engine._memtomem_version", "99.99.99")
    assert not (await comp.index_engine.index_file(source)).errors
    chunker.assert_called_once()


# --------------------------------------------------------------------------
# The receipt policy covers the whole projection, not just the guard input
# --------------------------------------------------------------------------


def _masking_manifest(source: Path, content: str, spans: list[list[int]]) -> str:
    return json.dumps(
        {
            "version": 1,
            "sources": {
                str(source.resolve()): {
                    "source_sha256": hashlib.sha256(content.encode()).hexdigest(),
                    "spans": spans,
                }
            },
        }
    )


@pytest.mark.anyio
async def test_manifest_span_change_invalidates_a_receipt(bm25_only_components, monkeypatch):
    """Same bytes, different span count, must still re-chunk.

    A line that already reads ``# [REDACTED]`` masks to itself, so a manifest
    claiming that span produces byte-identical ``content`` *and* ``guard_content``
    while ``redaction_count`` goes 0 -> 1. That count stamps
    ``source_read_only=True`` and the masking note on every chunk, so a receipt
    keyed on text alone preserved writable chunks for a source that had just
    become read-only.
    """
    comp, directory = bm25_only_components
    engine = comp.index_engine
    source = directory / "masked.md"
    content = "# [REDACTED]\n\nAn ordinary nonsecret body line.\n"
    source.write_text(content)

    manifest = directory / "masking.json"
    # The path stays constant across both writes: changing it would move
    # ``index_masking_manifest_path`` and invalidate the receipt by itself,
    # which is not the hole being pinned.
    manifest.write_text(_masking_manifest(source, content, []))
    object.__setattr__(engine._config, "index_masking_manifest_path", str(manifest))

    assert not (await engine.index_file(source)).errors

    chunker = Mock(wraps=engine.chunk_content)
    monkeypatch.setattr(engine, "chunk_content", chunker)
    assert not (await engine.index_file(source)).errors
    chunker.assert_not_called()  # unchanged everything -> receipt hit

    manifest.write_text(_masking_manifest(source, content, [[1, 1]]))
    assert not (await engine.index_file(source)).errors
    chunker.assert_called_once()


# --------------------------------------------------------------------------
# Dedup probes embed on the document side
# --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_is_duplicate_embeds_through_the_document_side(bm25_only_components):
    """``is_duplicate`` compares against stored passages, so it must embed as one.

    With an asymmetric model ``embed_query`` prefixes "query: " and lands the
    probe away from the stored rows, pushing cosine under the hard-coded
    threshold so an exact re-add stops reading as a duplicate.
    """
    comp, _ = bm25_only_components
    engine = comp.index_engine
    used: list[str] = []

    async def _texts(texts, **_kwargs):
        used.append("embed_texts")
        return [[0.0] * max(engine._embedder.dimension, 1) for _ in texts]

    async def _query(_text):
        used.append("embed_query")
        return [0.0] * max(engine._embedder.dimension, 1)

    engine._embedder.embed_texts = _texts
    engine._embedder.embed_query = _query

    await engine.is_duplicate("some indexed text")

    assert used == ["embed_texts"]


# --------------------------------------------------------------------------
# Document probes: passage role, truncation allowed (#2461)
# --------------------------------------------------------------------------


def _e5_probe_embedder(monkeypatch) -> tuple[OnnxEmbedder, MagicMock]:
    """A real E5 ``OnnxEmbedder`` whose tokenizer flags every input as over budget.

    The fake model records the exact strings inference received, which is the
    only place the role shows: canned storage scores cannot tell a query vector
    from a passage vector, so asserting on results alone would pass a caller
    that regressed to ``embed_query``.
    """
    from memtomem.embedding.profiles import E5_MODEL

    embedder = OnnxEmbedder(EmbeddingConfig(provider="onnx", model=E5_MODEL, dimension=384))
    model = _fake_embedding_model([[0.5, 0.5]])
    embedder._model = model
    embedder._tokenizer = _AlwaysTruncatingTokenizer()
    embedder._active_max_sequence_tokens = 512
    monkeypatch.setattr(embedder, "_get_model", lambda: model)
    return embedder, model


def _inference_inputs(model: MagicMock) -> list[str]:
    return [text for call in model.embed.call_args_list for text in call.args[0]]


@pytest.mark.anyio
async def test_onnx_probe_uses_passage_role_and_truncates(monkeypatch, caplog):
    embedder, model = _e5_probe_embedder(monkeypatch)
    try:
        with caplog.at_level("WARNING"):
            assert await embedder.embed_probe(_LONG_INPUT) == [0.5, 0.5]
        assert _inference_inputs(model) == ["passage: " + _LONG_INPUT]
        assert "truncated 1 input" in caplog.text

        # Ingress keeps refusing, and the query side keeps its own role.
        with pytest.raises(EmbeddingError, match="exceeds 512 tokens"):
            await embedder.embed_texts([_LONG_INPUT])
        await embedder.embed_query("질문")
        assert _inference_inputs(model)[-1] == "query: 질문"
        with pytest.raises(EmbeddingError, match="empty"):
            await embedder.embed_probe("  ")
    finally:
        await embedder.close()


@pytest.mark.anyio
async def test_onnx_probe_adds_no_prefix_for_symmetric_models(monkeypatch):
    embedder = _oversized_embedder(monkeypatch)  # bge-m3
    try:
        assert await embedder.embed_probe("some text") == [0.5]
        assert _inference_inputs(embedder._model) == ["some text"]
    finally:
        await embedder.close()


@pytest.mark.anyio
async def test_detect_conflicts_probes_long_content_as_a_passage(monkeypatch):
    from memtomem.models import Chunk, ChunkMetadata
    from memtomem.search.conflict import detect_conflicts
    from memtomem.storage.base import SearchResult

    embedder, model = _e5_probe_embedder(monkeypatch)
    chunk = Chunk(
        content="entirely different wording here",
        metadata=ChunkMetadata(source_file=Path("/notes.md")),
        embedding=[],
    )

    class _Storage:
        async def dense_search(self, embedding, top_k=20, **_kwargs):
            return [SearchResult(chunk=chunk, score=0.9, rank=1, source="dense")]

    try:
        got = await detect_conflicts(_LONG_INPUT, _Storage(), embedder)
    finally:
        await embedder.close()

    assert [c.existing_chunk for c in got] == [chunk]
    assert _inference_inputs(model) == ["passage: " + _LONG_INPUT]


@pytest.mark.anyio
async def test_formation_evidence_probes_long_content_as_a_passage(monkeypatch):
    from memtomem.formation import candidate_neighbour_evidence

    embedder, model = _e5_probe_embedder(monkeypatch)

    class _Storage:
        dense_enabled = True

        async def get_dense_coverage(self, _project_root=None):
            return {"total": 3, "with_dense": 3}

        async def dense_search(self, embedding, top_k=20, **_kwargs):
            return []

    try:
        envelope = await candidate_neighbour_evidence(
            _Storage(), embedder, {"id": "c1", "content": _LONG_INPUT}
        )
    finally:
        await embedder.close()

    assert envelope["status"] == "available"
    assert envelope["version"] == "neighbour-v2"
    assert _inference_inputs(model) == ["passage: " + _LONG_INPUT]


@pytest.mark.anyio
async def test_formation_evidence_reports_empty_content_as_unavailable():
    from memtomem.formation import candidate_neighbour_evidence

    searched: list[object] = []

    class _Embedder:
        async def embed_texts(self, texts):
            return [[0.5, 0.5] for _ in texts]

    class _Storage:
        dense_enabled = True

        async def dense_search(self, embedding, **_kwargs):
            searched.append(embedding)
            return []

    envelope = await candidate_neighbour_evidence(
        _Storage(), _Embedder(), {"id": "c1", "content": "   "}
    )

    assert envelope["status"] == "unavailable"
    assert envelope["neighbours"] == []
    assert searched == []


@pytest.mark.anyio
async def test_conflict_probes_reject_blank_content_before_searching():
    from memtomem.search.conflict import detect_conflicts, find_neighbours

    searched: list[object] = []

    class _Embedder:
        async def embed_texts(self, texts):
            return [[0.5, 0.5] for _ in texts]

    class _Storage:
        async def dense_search(self, embedding, **_kwargs):
            searched.append(embedding)
            return []

    with pytest.raises(EmbeddingError, match="empty"):
        await find_neighbours(" \t", _Storage(), _Embedder())
    assert await detect_conflicts(" \t", _Storage(), _Embedder()) == []
    assert searched == []


@pytest.mark.anyio
async def test_is_duplicate_detects_a_long_re_add(bm25_only_components, monkeypatch):
    """The ingress refusal used to be swallowed as "not a duplicate"."""
    comp, _ = bm25_only_components
    engine = comp.index_engine
    embedder, model = _e5_probe_embedder(monkeypatch)
    hit = MagicMock(score=0.95)

    async def _dense_search(*_args, **_kwargs):
        return [hit]

    monkeypatch.setattr(engine, "_embedder", embedder)
    monkeypatch.setattr(engine._storage, "dense_search", _dense_search)
    try:
        assert await engine.is_duplicate(_LONG_INPUT) is True
    finally:
        await embedder.close()
    assert _inference_inputs(model) == ["passage: " + _LONG_INPUT]


@pytest.mark.anyio
async def test_probe_helper_ignores_capabilities_mocks_fabricate():
    from unittest.mock import AsyncMock

    from memtomem.embedding.probe import embed_document_probe

    for double in (MagicMock(), AsyncMock()):
        double.embed_texts = AsyncMock(return_value=[[1.0]])
        assert await embed_document_probe(double, "text") == [1.0]
        double.embed_texts.assert_awaited_once_with(["text"])
        double.embed_probe.assert_not_called()


@pytest.mark.anyio
async def test_probe_helper_uses_an_explicitly_attached_capability():
    from types import SimpleNamespace

    from memtomem.embedding.probe import embed_document_probe

    async def _probe(text):
        return [2.0]

    async def _texts(texts):
        raise AssertionError("fallback must not run when the capability exists")

    assert await embed_document_probe(
        SimpleNamespace(embed_probe=_probe, embed_texts=_texts), "text"
    ) == [2.0]


@pytest.mark.anyio
async def test_probe_helper_rejects_empty_input_and_empty_results():
    from types import SimpleNamespace

    from memtomem.embedding.probe import embed_document_probe

    calls: list[object] = []

    async def _texts(texts):
        calls.append(texts)
        return []

    embedder = SimpleNamespace(embed_texts=_texts)
    with pytest.raises(EmbeddingError, match="empty"):
        await embed_document_probe(embedder, " \n")
    assert calls == []
    with pytest.raises(EmbeddingError, match="No embeddings"):
        await embed_document_probe(embedder, "text")


# --------------------------------------------------------------------------
# The tokenizer fingerprint tracks the file, not just the configured path
# --------------------------------------------------------------------------


def _fingerprint_stub(config: IndexingConfig):
    """Minimal `self` for ``IndexEngine._chunk_tokenizer_fingerprint``."""

    class _Stub:
        _chunk_tokenizer_path = None

    stub = _Stub()
    stub._config = config
    return stub


def test_replacing_the_tokenizer_in_place_changes_the_fingerprint(tmp_path):
    """`validate_budget_configuration` restart-guards the path, not the bytes.

    ``TokenBudget`` keys its digest on mtime/size, so a tokenizer swapped in
    place immediately changes what the chunker produces. Caching one fingerprint
    for the engine's lifetime would leave the receipt policy matching while the
    chunker had already moved — reusing chunks the current tokenizer would not
    produce.
    """
    from memtomem.indexing.engine import IndexEngine

    tok = tmp_path / "tokenizer.json"
    tok.write_bytes(b'{"version": 1}')
    config = IndexingConfig(
        hard_max_chunk_tokens=384, chunk_tokenizer_path=str(tok), memory_dirs=[]
    )
    stub = _fingerprint_stub(config)

    first = IndexEngine._chunk_tokenizer_fingerprint(stub)
    assert stub._chunk_tokenizer_path is not None, "path resolution should be cached"

    tok.write_bytes(b'{"version": 2, "deliberately": "a different size"}')
    assert IndexEngine._chunk_tokenizer_fingerprint(stub) != first


def test_unchanged_tokenizer_keeps_one_fingerprint(tmp_path):
    from memtomem.indexing.engine import IndexEngine

    tok = tmp_path / "tokenizer.json"
    tok.write_bytes(b'{"version": 1}')
    config = IndexingConfig(
        hard_max_chunk_tokens=384, chunk_tokenizer_path=str(tok), memory_dirs=[]
    )
    stub = _fingerprint_stub(config)
    assert IndexEngine._chunk_tokenizer_fingerprint(
        stub
    ) == IndexEngine._chunk_tokenizer_fingerprint(stub)


def test_legacy_budget_reports_no_tokenizer_identity():
    from memtomem.indexing.engine import IndexEngine

    stub = _fingerprint_stub(IndexingConfig(hard_max_chunk_tokens=0, memory_dirs=[]))
    assert IndexEngine._chunk_tokenizer_fingerprint(stub) == "legacy"


@pytest.mark.anyio
async def test_is_duplicate_refuses_empty_text_without_embedding(bm25_only_components):
    """The document-side call does not reject empty input the way embed_query did."""
    comp, _ = bm25_only_components
    engine = comp.index_engine
    called: list[str] = []

    async def _texts(texts, **_kwargs):
        called.append("embed_texts")
        return [[0.0] * max(engine._embedder.dimension, 1) for _ in texts]

    engine._embedder.embed_texts = _texts
    assert await engine.is_duplicate("   ") is False
    assert called == []


# --------------------------------------------------------------------------
# Workflow job-level env may only use contexts available there
# --------------------------------------------------------------------------

# GitHub's context-availability table gives ``jobs.<job_id>.env`` exactly
# github/needs/strategy/matrix/vars/secrets/inputs, and
# ``jobs.<job_id>.steps.env`` those plus job/runner/env/steps. The difference is
# therefore a closed set of four, which is what makes a deny-list precise here —
# an allow-list would also flag every function name and literal the matcher
# happens to see. Naming one of these four does not fail the job: it makes the
# whole *file* invalid, so GitHub emits a zero-job startup failure on every push
# and no step ever reports why.
_JOB_ENV_CONTEXTS = frozenset(
    {"github", "needs", "strategy", "matrix", "vars", "secrets", "inputs"}
)
_STEP_ONLY_CONTEXTS = frozenset({"job", "runner", "env", "steps"})
# Every bare identifier inside a ``${{ ... }}`` expression that is followed by a
# member access — a dot or a subscript. Matching only "right after ``${{``"
# missed a forbidden context wrapped in a function call, reached through
# ``runner['temp']``, or sitting second in the expression.
_EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
_ACCESSED_NAME = re.compile(r"(?<![\w'\".])([a-zA-Z_][a-zA-Z0-9_-]*)\s*(?=[.\[])")


def _forbidden_contexts(value: str) -> set[str]:
    """Contexts referenced in *value* that a job-level ``env`` may not use."""
    found: set[str] = set()
    for expression in _EXPRESSION.findall(str(value)):
        for name in _ACCESSED_NAME.findall(expression):
            if name in _STEP_ONLY_CONTEXTS:
                found.add(name)
    return found


@pytest.mark.parametrize(
    "value,expected",
    [
        ("${{ runner.temp }}/x", {"runner"}),
        ("${{ format('{0}', runner.temp) }}", {"runner"}),
        ("${{ runner['temp'] }}", {"runner"}),
        ("${{ matrix.os }}-${{ steps.a.outputs.b }}", {"steps"}),
        ("${{ github.workspace }}/${{ env.FOO }}", {"env"}),
        ("${{ matrix.os }}", set()),
        ("${{ github.sha }}", set()),
        ("plain-value", set()),
    ],
)
def test_forbidden_context_detection_shapes(value, expected):
    """The matcher has to be wrong-way strict, not just strict.

    A discovery matcher that misses a shape fails silently green, so each shape
    that has to be caught — and each that must not be — is pinned explicitly.
    """
    assert _forbidden_contexts(value) == expected


def test_workflow_job_env_uses_only_job_level_contexts():
    """`cpu-onnx-smoke.yml` shipped `${{ runner.temp }}` in job-level `env`.

    The symptom is silent: a startup failure has no jobs and no logs, so the run
    just reads "failure" with nothing to open. The allow-list is GitHub's
    published context-availability table for ``jobs.<job_id>.env``.
    """
    import yaml

    workflows = Path(__file__).resolve().parents[3] / ".github" / "workflows"
    assert workflows.is_dir(), workflows
    # Both extensions: GitHub honours either, and a guard that enumerates only
    # today's spelling stops covering the first file added with the other one.
    paths = sorted({*workflows.glob("*.yml"), *workflows.glob("*.yaml")})
    assert paths, f"no workflow files discovered under {workflows} — guard would pass vacuously"
    offenders: list[str] = []
    for path in paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for job_name, job in (document.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            for key, value in (job.get("env") or {}).items():
                for context in sorted(_forbidden_contexts(value)):
                    offenders.append(f"{path.name}: jobs.{job_name}.env.{key} -> {context}")
    assert not offenders, "job-level env may not reference these contexts: " + "; ".join(offenders)


# --------------------------------------------------------------------------
# Watcher backoff scheduling
# --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fully_backed_off_window_does_not_call_flush_at_all():
    """A window with nothing ready must not wake up to flush an empty set.

    A ready path is never held back by a backed-off one — it lands in ``ready``
    and is flushed on its own window. The cost being pinned here is the empty
    window: while the only pending path sits in a multi-second backoff, the loop
    used to fire once per debounce interval and hand ``_flush_batch`` an empty
    set each time, rewriting the window bookkeeping on every no-op.
    """
    watcher = FileWatcher(Mock(), IndexingConfig(), debounce_ms=20)
    blocked = Path("/blocked.md")
    flushed: list[set[str]] = []

    async def _flush(pending):
        flushed.append(set(pending))
        return {str(blocked)} & set(pending)  # blocked always needs a retry

    watcher._flush_batch = _flush  # type: ignore[method-assign]
    task = asyncio.create_task(watcher._process_events())
    try:
        await watcher._queue.put(blocked)
        # One real flush, then ~1.6-2.4s of backoff at attempt 1.
        await asyncio.wait_for(_until(lambda: len(flushed) >= 1), 2)
        assert watcher._retry_after.get(str(blocked), 0) > 0

        # Several debounce intervals of backoff must add no further calls.
        await asyncio.sleep(0.2)
        assert flushed == [{str(blocked)}], f"woke up to flush nothing: {flushed}"
    finally:
        watcher._retry_after.clear()
        watcher._retry_attempts.clear()
        await watcher._queue.put(_STOP_SENTINEL)
        await asyncio.wait_for(task, 2)


@pytest.mark.anyio
async def test_a_ready_path_is_flushed_while_another_is_backed_off():
    """The backoff is per path, so it must not gate an unrelated edit."""
    watcher = FileWatcher(Mock(), IndexingConfig(), debounce_ms=20)
    blocked, fresh = Path("/blocked.md"), Path("/fresh.md")
    flushed: list[set[str]] = []

    async def _flush(pending):
        flushed.append(set(pending))
        return {str(blocked)} & set(pending)

    watcher._flush_batch = _flush  # type: ignore[method-assign]
    task = asyncio.create_task(watcher._process_events())
    try:
        await watcher._queue.put(blocked)
        await asyncio.wait_for(_until(lambda: len(flushed) >= 1), 2)
        await watcher._queue.put(fresh)
        await asyncio.wait_for(_until(lambda: any(str(fresh) in batch for batch in flushed)), 1)
        # ``blocked`` is still backed off, so it must not ride along.
        assert not any(str(blocked) in batch for batch in flushed[1:])
    finally:
        watcher._retry_after.clear()
        watcher._retry_attempts.clear()
        await watcher._queue.put(_STOP_SENTINEL)
        await asyncio.wait_for(task, 2)


@pytest.mark.anyio
async def test_retry_deadlines_do_not_survive_a_restart():
    """Backoff is per-run scheduling state, not a durable fact."""
    watcher = FileWatcher(Mock(), IndexingConfig(), debounce_ms=20)
    stale = Path("/stale.md")
    watcher._retry_after[str(stale)] = 1e12
    watcher._retry_attempts[str(stale)] = 5

    task = asyncio.create_task(watcher._process_events())
    try:
        await asyncio.wait_for(_until(lambda: not watcher._retry_after), 1)
        assert watcher._retry_attempts == {}
    finally:
        await watcher._queue.put(_STOP_SENTINEL)
        await asyncio.wait_for(task, 2)


async def _until(predicate) -> None:
    while not predicate():
        await asyncio.sleep(0.01)
