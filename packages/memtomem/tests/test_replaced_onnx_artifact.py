"""A quantized ONNX artifact replaced under a running process (#4445).

The store's stamp names the artifact by its manifest hash, and the model loads
on first use. These run the real store, index engine, MCP tool, loader and
manifest check; only the FastEmbed model is faked. Its vectors point along the
axis of the weights it loaded, so each stored vector says which files made it.
"""

from __future__ import annotations

import hashlib
import json
import struct
from pathlib import Path
from types import SimpleNamespace

import pytest

import memtomem.config as config_module
from helpers import set_home
from memtomem.config import EmbeddingConfig, Mem2MemConfig
from memtomem.embedding import factory, onnx, profiles
from memtomem.embedding.identity import EmbeddingIdentity
from memtomem.errors import EmbeddingError
from memtomem.runtime.components import close_components, create_components
from memtomem.server.context import AppContext
from memtomem.server.tools.status_config import mem_embedding_reset

DIM = 1024
CHANGED = "ONNX artifact files changed"


class _FakeTextEmbedding:
    @staticmethod
    def list_supported_models():
        return []

    @staticmethod
    def add_custom_model(**_kwargs) -> None:
        pass

    def __init__(self, *, specific_model_path: str, **_kwargs) -> None:
        self._axis = b"AB".index((Path(specific_model_path) / "model.onnx").read_bytes())

    def embed(self, texts, **_kwargs):
        import numpy as np

        for _ in texts:
            vector = np.zeros(DIM, dtype=np.float32)
            vector[self._axis] = 1.0
            yield vector


class _Site:
    def __init__(self, tmp_path: Path) -> None:
        self.artifact = tmp_path / "artifact"
        self.artifact.mkdir()
        self.db = tmp_path / "store.db"
        self.notes = tmp_path / "notes"
        self.notes.mkdir()
        self.note = self.notes / "note.md"
        self.note.write_text("# Alpha\n\nalpha body\n", encoding="utf-8")
        self.digests: dict[str, str] = {}

    def install(self, weights: str) -> None:
        """Put the artifact whose weights are *weights* at the configured path."""
        (self.artifact / "model.onnx").write_bytes(weights.encode())
        (self.artifact / "tokenizer.json").write_bytes(b"tokenizer")
        files = {
            name: hashlib.sha256((self.artifact / name).read_bytes()).hexdigest()
            for name in ("model.onnx", "tokenizer.json")
        }
        manifest = {
            "schema": 1,
            "model": onnx.resolve_embedder_id("bge-m3"),
            "precision": "int8",
            "variant": "int8-arm64",
            "files": files,
        }
        (self.artifact / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.digests[profiles.variant_identity(str(self.artifact))] = weights

    def embedding(self) -> EmbeddingConfig:
        return EmbeddingConfig(
            provider="onnx",
            model="bge-m3",
            dimension=DIM,
            onnx_variant="int8-arm64",
            onnx_artifact_path=str(self.artifact),
        )

    async def start(self, **embedding):
        config = Mem2MemConfig()
        config.storage.sqlite_path = self.db
        config.indexing.memory_dirs = [self.notes]
        config.embedding = self.embedding().model_copy(update=embedding)
        return await create_components(config)

    async def index(self, comp) -> list[str]:
        stats = await comp.index_engine.index_file(self.note, force=True)
        assert stats.indexed_chunks == (0 if stats.errors else 1)
        return list(stats.errors)

    def stored(self, comp) -> tuple[str, list[str]]:
        """``(stamped artifact, artifact behind each stored vector)``."""
        db = comp.storage._get_db()
        policy = comp.storage.stored_embedding_info["policy_fingerprint"]
        made_by = []
        for (blob,) in db.execute("SELECT embedding FROM chunks_vec"):
            made_by.append("AB"[struct.unpack(f"<{DIM}f", blob).index(1.0)])
        return self.digests[policy.rsplit(":", 1)[-1]], made_by


async def _reset(comp, mode: str = "apply_current") -> str:
    lifespan = SimpleNamespace(lifespan_context=AppContext.from_components(comp))
    return await mem_embedding_reset(mode=mode, ctx=SimpleNamespace(request_context=lifespan))


@pytest.fixture
def site(tmp_path, tmp_path_factory, monkeypatch):
    fastembed = pytest.importorskip("fastembed")
    set_home(monkeypatch, tmp_path_factory.mktemp("home"))
    monkeypatch.setattr(config_module, "load_config_overrides", lambda _config: None)
    monkeypatch.setattr(config_module, "load_config_d", lambda _config: None)
    monkeypatch.setattr(fastembed, "TextEmbedding", _FakeTextEmbedding)
    monkeypatch.setattr(profiles.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(onnx, "_register_custom_models_if_needed", lambda: None)
    monkeypatch.setattr(onnx, "_static_catalog_ids", frozenset)
    monkeypatch.setattr(onnx, "_is_static_model", lambda _model: False)
    monkeypatch.setattr(onnx, "_verify_cpu_mem_arena", lambda *_args: None)
    monkeypatch.setattr(onnx, "_configure_tokenizer_limit", lambda *_args: (None, None))
    site = _Site(tmp_path)
    site.install("A")
    return site


async def test_reset_is_refused_once_the_loaded_artifact_was_replaced(site):
    comp = await site.start()
    try:
        assert await site.index(comp) == []
        site.install("B")
        out = await _reset(comp)
        assert "nothing was changed" in out and CHANGED in out and "Restart the MCP server" in out
        assert site.stored(comp) == ("A", ["A"])
    finally:
        await close_components(comp)

    # The way out the message names: a restart sees the mismatch, and its reset works.
    comp = await site.start()
    try:
        assert comp.embedding_broken is not None
        assert "DB reset to" in await _reset(comp)
        assert await site.index(comp) == []
        assert site.stored(comp) == ("B", ["B"])
    finally:
        await close_components(comp)


async def test_an_artifact_replaced_before_the_first_use_is_not_loaded(site):
    comp = await site.start()
    try:
        site.install("B")
        errors = await site.index(comp)
        assert len(errors) == 1 and CHANGED in errors[0]
        assert site.stored(comp) == ("A", [])
        assert (await comp.storage.get_stats())["total_chunks"] == 0
        _results, stats = await comp.search_pipeline.search("alpha")
        assert CHANGED in stats.dense_error and "Restart this process" in stats.dense_error
        assert CHANGED in comp.embedder._load_error and comp.embedder._loading is False

        site.install("A")
        assert await site.index(comp) == []
        assert site.stored(comp) == ("A", ["A"])
        assert comp.embedder._load_error is None
    finally:
        await close_components(comp)


async def test_the_loader_checks_the_files_the_identity_was_taken_from(site, monkeypatch):
    build = factory._build_embedder

    def replaced_in_between(*args):
        site.install("B")
        return build(*args)

    monkeypatch.setattr(factory, "_build_embedder", replaced_in_between)
    embedder = factory.create_embedder(site.embedding())
    try:
        with pytest.raises(EmbeddingError, match=CHANGED):
            await embedder.embed_texts(["alpha"])
    finally:
        await embedder.close()


async def test_reset_with_unchanged_files_still_works(site):
    comp = await site.start()
    try:
        assert await site.index(comp) == []
        assert "DB reset to" in await _reset(comp)
        assert await site.index(comp) == []
        assert site.stored(comp) == ("A", ["A"])
    finally:
        await close_components(comp)


async def test_reset_after_a_revert_compares_with_the_rebuilt_embedder(site):
    await close_components(await site.start())

    # The token cap is part of the policy, so this start is a mismatch to revert.
    # The store has no vectors, so the revert takes the files that are there now.
    comp = await site.start(max_sequence_tokens=256)
    try:
        site.install("B")
        assert "Reverted to stored" in await _reset(comp, "revert_to_stored")
        assert "DB reset to" in await _reset(comp)
        assert await site.index(comp) == []
        assert site.stored(comp) == ("B", ["B"])
        site.install("A")
        assert CHANGED in await _reset(comp)
        assert site.stored(comp) == ("B", ["B"])
    finally:
        await close_components(comp)


async def test_a_closed_embedder_stays_closed_when_the_files_come_back(site):
    embedder = factory.create_embedder(site.embedding())
    site.install("B")
    with pytest.raises(EmbeddingError, match=CHANGED):
        await embedder.embed_texts(["alpha"])
    await embedder.close()
    site.install("A")
    with pytest.raises(EmbeddingError, match="embedder is closed"):
        embedder._get_model()  # as the warmup calls it


async def test_an_embedder_built_directly_loads_whatever_is_there(site):
    embedder = onnx.OnnxEmbedder(site.embedding())
    site.install("B")
    try:
        assert (await embedder.embed_texts(["alpha"]))[0][1] == 1.0
    finally:
        await embedder.close()


def test_only_a_quantized_policy_names_an_artifact(site):
    quantized = EmbeddingIdentity.from_config(site.embedding())
    assert quantized.artifact_digest == profiles.variant_identity(str(site.artifact))
    e5 = site.embedding().model_copy(update={"model": "multilingual-e5-small", "dimension": 384})
    assert EmbeddingIdentity.from_config(e5).artifact_digest == quantized.artifact_digest
    for config in (
        EmbeddingConfig(provider="none"),
        EmbeddingConfig(provider="ollama", model="bge-m3", dimension=DIM),
        EmbeddingConfig(provider="onnx", model="bge-m3", dimension=DIM),
        EmbeddingConfig(provider="onnx", model="multilingual-e5-small"),
    ):
        assert EmbeddingIdentity.from_config(config).artifact_digest is None
