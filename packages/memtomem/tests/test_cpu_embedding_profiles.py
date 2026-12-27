"""CPU profile contracts and completed-generation reuse regressions."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from memtomem.config import (
    EmbeddingConfig,
    IndexingConfig,
    Mem2MemConfig,
    embedding_policy_fingerprint,
    stored_policy_variant_conflict,
    validation_error_message,
)
from memtomem.embedding import profiles
from memtomem.embedding.profiles import E5_TOKENIZER
from memtomem.indexing.watcher import FileWatcher, _STOP_SENTINEL


@pytest.mark.parametrize("provider", ["onnx", "ONNX"])
def test_default_e5_budget_contract(provider):
    config = Mem2MemConfig(embedding=EmbeddingConfig(provider=provider))
    assert config.embedding.model == "multilingual-e5-small"
    assert (config.embedding.dimension, config.embedding.max_sequence_tokens) == (384, 512)
    assert (config.embedding.threads, config.embedding.onnx_batch_size) == (2, 4)
    assert config.indexing.chunk_tokenizer_path == E5_TOKENIZER
    assert config.indexing.chunk_input_prefix == "passage: "
    assert config.indexing.hard_max_chunk_tokens == 384


# The E5 policy as stamped before #2602; the canonical spellings must keep it.
_E5_POLICY = (
    "onnx:v1:max_sequence_tokens=512"
    ":e5=614241f622f53c4eeff9890bdc4f31cfecc418b3"
    ":tokenizer=0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"
    ":mean:l2:query-passage:v1"
)


@pytest.mark.parametrize(
    "model",
    [
        "multilingual-e5-small",
        "intfloat/multilingual-e5-small",
        "intfloat/Multilingual-E5-Small",
        "MULTILINGUAL-E5-SMALL",
    ],
)
def test_e5_profile_and_policy_in_any_case(model):
    """FastEmbed loads any case of the E5 id, so every case gets its profile (#2602)."""
    config = Mem2MemConfig(embedding=EmbeddingConfig(provider="onnx", model=model))
    assert config.embedding.model == model
    assert (config.embedding.dimension, config.embedding.max_sequence_tokens) == (384, 512)
    assert (config.embedding.threads, config.embedding.onnx_batch_size) == (2, 4)
    assert config.indexing.chunk_tokenizer_path == E5_TOKENIZER
    assert embedding_policy_fingerprint(config.embedding) == _E5_POLICY


def test_e5_policy_survives_a_post_construction_model_assignment():
    """Sections do not validate assignment; revert-to-stored and web startup
    assign ``model`` directly, so the policy must not depend on the validator."""
    embedding = EmbeddingConfig(provider="onnx", model="multilingual-e5-small")
    embedding.model = "intfloat/Multilingual-E5-Small"
    assert embedding_policy_fingerprint(embedding) == _E5_POLICY


def _quantized_e5(artifact: Path, variant: str = "int8-arm64") -> EmbeddingConfig:
    return EmbeddingConfig(
        provider="onnx",
        model="multilingual-e5-small",
        onnx_variant=variant,
        onnx_artifact_path=str(artifact),
    )


@pytest.fixture
def artifact(tmp_path: Path) -> Path:
    directory = tmp_path / "artifact"
    directory.mkdir()
    # The policy hashes the manifest bytes; nothing reads its content here.
    (directory / "manifest.json").write_text('{"a": 1}', encoding="utf-8")
    return directory


@pytest.mark.parametrize(
    "stored_policy",
    [
        None,
        "",
        "stored-policy",
        "none:v1",
        "onnx:v1:max_sequence_tokens=0",
        # E5 stamped before the E5 extra existed.
        "onnx:v1:max_sequence_tokens=1024",
        _E5_POLICY,
    ],
)
def test_an_fp32_revert_accepts_every_policy_without_a_variant_suffix(stored_policy):
    """#2617: variants and their suffix postdate the policy row, so a policy
    without one was written for fp32 vectors, backfills included."""
    fp32 = EmbeddingConfig(provider="onnx", model="multilingual-e5-small")
    assert stored_policy_variant_conflict(stored_policy, fp32) is None


def test_an_fp32_revert_refuses_a_store_built_quantized(artifact):
    stored = embedding_policy_fingerprint(_quantized_e5(artifact))
    fp32 = EmbeddingConfig(provider="onnx", model="multilingual-e5-small")

    reason = stored_policy_variant_conflict(stored, fp32)

    assert reason is not None
    assert "onnx_variant='int8-arm64'" in reason and "keeps fp32" in reason


def test_a_quantized_revert_accepts_the_variant_and_artifact_the_store_was_built_with(artifact):
    rebuilt = _quantized_e5(artifact)
    assert stored_policy_variant_conflict(embedding_policy_fingerprint(rebuilt), rebuilt) is None


@pytest.mark.parametrize(
    "stored_policy",
    [
        None,
        "",
        "stored-policy",
        # A populated ONNX store once opened under ``provider=none`` (#2617).
        "none:v1",
        "onnx:v1:max_sequence_tokens=0",
        "onnx:v1:max_sequence_tokens=1024",
        _E5_POLICY,
    ],
)
def test_a_quantized_revert_refuses_every_policy_without_its_suffix(artifact, stored_policy):
    reason = stored_policy_variant_conflict(stored_policy, _quantized_e5(artifact))
    assert reason is not None
    assert "onnx_variant='fp32'" in reason


def test_a_quantized_revert_refuses_another_variant(artifact):
    stored = embedding_policy_fingerprint(_quantized_e5(artifact, "int8-avx2"))

    reason = stored_policy_variant_conflict(stored, _quantized_e5(artifact))

    assert reason is not None
    assert "onnx_variant='int8-avx2'" in reason
    assert "different artifact" not in reason


def test_a_quantized_revert_refuses_the_same_variant_from_another_artifact(artifact, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (other / "manifest.json").write_text('{"b": 2}', encoding="utf-8")
    stored = embedding_policy_fingerprint(_quantized_e5(other))

    reason = stored_policy_variant_conflict(stored, _quantized_e5(artifact))

    assert reason is not None
    assert "different artifact" in reason
    # The variant already matches; only the artifact path resolves it.
    assert "embedding.onnx_artifact_path" in reason


def test_a_quantized_revert_whose_manifest_is_gone_is_refused(artifact):
    rebuilt = _quantized_e5(artifact)
    stored = embedding_policy_fingerprint(rebuilt)
    (artifact / "manifest.json").unlink()

    reason = stored_policy_variant_conflict(stored, rebuilt)

    assert reason is not None
    assert "manifest is unreadable" in reason


def test_e5_contract_error_names_the_canonical_id_for_another_spelling():
    with pytest.raises(ValueError, match=r"'intfloat/Multilingual-E5-Small' is intfloat/multi"):
        EmbeddingConfig(provider="onnx", model="intfloat/Multilingual-E5-Small", dimension=1024)


def test_existing_bge_config_is_preserved():
    config = Mem2MemConfig(
        embedding=EmbeddingConfig(provider="onnx", model="bge-m3", dimension=1024)
    )
    assert config.embedding.dimension == 1024
    assert not config.indexing.chunk_input_prefix


@pytest.mark.parametrize("override", [{"dimension": 1024}, {"max_sequence_tokens": 0}])
def test_e5_rejects_incompatible_model_contract(override):
    with pytest.raises(ValueError):
        EmbeddingConfig(provider="onnx", **override)


_E5_VALUE_ERRORS = [
    ({"dimension": 1024}, "multilingual-e5-small requires dimension=384"),
    ({"max_sequence_tokens": 0}, "multilingual-e5-small requires max_sequence_tokens=512"),
]


@pytest.mark.parametrize("blank", [{}, {"model": ""}], ids=["omitted", "blank"])
@pytest.mark.parametrize("override, requirement", _E5_VALUE_ERRORS)
def test_e5_error_says_the_model_was_auto_selected(blank, override, requirement):
    """#2462: the user never named E5, so the error says so and names the fixes."""
    (field,) = override
    with pytest.raises(ValidationError) as excinfo:
        EmbeddingConfig(provider="onnx", **blank, **override)

    assert validation_error_message(excinfo.value) == (
        f"{requirement} (embedding.model is empty, so multilingual-e5-small was selected "
        "automatically; set embedding.model and embedding.dimension for the model you intend, "
        f"for example bge-m3 and 1024, or remove embedding.{field})"
    )


@pytest.mark.parametrize("override, requirement", _E5_VALUE_ERRORS)
def test_e5_error_for_a_named_model_is_unchanged(override, requirement):
    with pytest.raises(ValidationError) as excinfo:
        EmbeddingConfig(provider="onnx", model="multilingual-e5-small", **override)

    assert validation_error_message(excinfo.value) == requirement


@pytest.mark.parametrize("override, requirement", _E5_VALUE_ERRORS)
def test_the_auto_selected_e5_error_remedies_load(override, requirement):
    removed = EmbeddingConfig(provider="onnx")
    assert (removed.dimension, removed.max_sequence_tokens) == (384, 512)

    values = {**override, "model": "bge-m3", "dimension": 1024}
    named = EmbeddingConfig(provider="onnx", **values)
    assert (named.model, named.dimension) == ("bge-m3", 1024)
    assert named.max_sequence_tokens == override.get("max_sequence_tokens", 1024)


async def test_continuous_events_cannot_starve_maximum_wait():
    watcher = FileWatcher(Mock(), IndexingConfig(), debounce_ms=100)
    watcher._max_wait_s = 0.04
    flushed = asyncio.Event()

    async def flush(paths):
        flushed.set()
        return set()

    watcher._flush_batch = flush
    task = asyncio.create_task(watcher._process_events())

    async def produce():
        # Keep input continuous until cancellation. Sub-millisecond timer
        # rounding on Windows can exhaust a finite producer before the deadline.
        while True:
            await watcher._queue.put(Path("/tmp/updated.md"))
            await asyncio.sleep(0)

    producer = asyncio.create_task(produce())
    try:
        await asyncio.wait_for(flushed.wait(), 2)
        assert not producer.done()
    finally:
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
        await asyncio.wait_for(watcher._queue.put(_STOP_SENTINEL), 1)
        await asyncio.wait_for(task, 2)


async def test_receipt_skips_chunker_but_changed_source_invalidates(
    bm25_only_components, monkeypatch
):
    comp, directory = bm25_only_components
    source = directory / "receipt.md"
    source.write_text("# Receipt\n\nAn ordinary nonsecret memory.\n")
    assert not (await comp.index_engine.index_file(source)).errors
    original = comp.index_engine.chunk_content
    chunker = Mock(wraps=original)
    monkeypatch.setattr(comp.index_engine, "chunk_content", chunker)
    result = await comp.index_engine.index_file(source)
    assert not result.errors
    chunker.assert_not_called()
    source.write_text("# Receipt\n\nA changed ordinary memory.\n")
    assert not (await comp.index_engine.index_file(source)).errors
    chunker.assert_called_once()


def test_late_bge_override_does_not_inherit_generated_e5_budgets(tmp_path, monkeypatch):
    import json
    import memtomem.config as module
    from memtomem.embedding.profiles import apply_e5_defaults

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"embedding": {"model": "bge-m3", "dimension": 1024}}))
    monkeypatch.setattr(module, "_CONFIG_OVERRIDE_PATH", path)
    config = Mem2MemConfig(embedding=EmbeddingConfig(provider="onnx"))
    module.load_config_overrides(config, migrate=False)
    apply_e5_defaults(config)
    assert config.embedding.model == "bge-m3"
    assert config.embedding.max_sequence_tokens == 1024
    assert config.indexing.hard_max_chunk_tokens == 0
    assert not config.indexing.chunk_input_prefix


def test_late_e5_override_keeps_unspecified_profile_defaults(tmp_path, monkeypatch):
    import json
    import memtomem.config as module
    from memtomem.embedding.profiles import apply_e5_defaults

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {"embedding": {"provider": "onnx"}, "indexing": {"memory_dirs": [str(tmp_path)]}}
        )
    )
    monkeypatch.setattr(module, "_CONFIG_OVERRIDE_PATH", path)
    config = Mem2MemConfig()
    module.load_config_overrides(config, migrate=False)
    apply_e5_defaults(config)
    assert config.embedding.dimension == 384
    assert config.embedding.max_sequence_tokens == 512
    assert config.indexing.chunk_tokenizer_path == E5_TOKENIZER


async def test_receipt_invalidates_when_stored_metadata_changes(bm25_only_components, monkeypatch):
    comp, directory = bm25_only_components
    source = directory / "receipt-state.md"
    source.write_text("# Receipt\n\nAn ordinary memory.\n")
    assert not (await comp.index_engine.index_file(source)).errors
    comp.storage._get_db().execute(
        "UPDATE chunks SET source_read_only=1 WHERE source_file=?", (str(source),)
    )
    comp.storage._get_db().commit()
    chunker = Mock(wraps=comp.index_engine.chunk_content)
    monkeypatch.setattr(comp.index_engine, "chunk_content", chunker)
    assert not (await comp.index_engine.index_file(source)).errors
    chunker.assert_called_once()


async def test_e5_roles_are_added_on_both_public_embedding_paths(monkeypatch):
    from memtomem.embedding.onnx import OnnxEmbedder

    embedder = OnnxEmbedder(EmbeddingConfig(provider="onnx"))
    observed = []

    def capture(texts, *args, **kwargs):
        observed.extend(texts)
        return [[0.0] * 384 for _ in texts]

    monkeypatch.setattr(embedder, "_embed_sync", capture)
    try:
        await embedder.embed_texts(["한국어 문서"])
        await embedder.embed_query("한국어 질문")
        assert observed == ["passage: 한국어 문서", "query: 한국어 질문"]
    finally:
        await embedder.close()


def test_artifact_switch_requires_restart():
    from memtomem.chunking.bounded import validate_budget_configuration

    old = Mem2MemConfig()
    candidate = old.model_copy(deep=True)
    candidate.embedding.onnx_variant = "int8-arm64"
    candidate.embedding.onnx_artifact_path = "/unused-artifact"
    with pytest.raises(ValueError, match="restart"):
        validate_budget_configuration(candidate, old)


def test_quantized_e5_budget_uses_local_artifact_tokenizer(tmp_path):
    config = Mem2MemConfig(
        embedding=EmbeddingConfig(
            provider="onnx", onnx_variant="int8-arm64", onnx_artifact_path=str(tmp_path)
        )
    )
    assert config.indexing.chunk_tokenizer_path == str(tmp_path / "tokenizer.json")
    assert config.indexing.chunk_input_prefix == "passage: "


@pytest.mark.parametrize("model", ["bge-m3", "BAAI/bge-m3", "baai/BGE-M3", "BGE-M3"])
def test_quantized_bge_m3_accepted_in_any_case(tmp_path, model):
    # #2608: the allowlist resolves the name as the loader does.
    config = EmbeddingConfig(
        provider="onnx",
        model=model,
        dimension=1024,
        onnx_variant="int8-arm64",
        onnx_artifact_path=str(tmp_path),
    )
    assert config.model == model


@pytest.mark.parametrize("model", ["all-MiniLM-L6-v2", "bge-small-en-v1.5", "bge-m3-extra"])
def test_quantized_profile_still_refuses_other_models(tmp_path, model):
    with pytest.raises(ValueError, match="quantized CPU profiles support ONNX E5-small and BGE-M3"):
        EmbeddingConfig(
            provider="onnx",
            model=model,
            dimension=384,
            onnx_variant="int8-arm64",
            onnx_artifact_path=str(tmp_path),
        )


def test_local_artifact_validation_needs_no_hub_cache(tmp_path, monkeypatch):
    import hashlib
    import json
    from memtomem.embedding import profiles

    (tmp_path / "model.onnx").write_bytes(b"fixture-model")
    (tmp_path / "tokenizer.json").write_bytes(b"fixture-tokenizer")
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    manifest = {
        "schema": 1,
        "model": profiles.E5_MODEL,
        "revision": profiles.E5_REVISION,
        "precision": "int8",
        "variant": "int8-arm64",
        "files": hashes,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(profiles.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(profiles, "E5_TOKENIZER_SHA256", hashes["tokenizer.json"])

    def no_download(*args):
        raise AssertionError("Local artifact must not require a separate Hub cache")

    monkeypatch.setattr(profiles, "resolve_tokenizer", no_download)
    profiles.artifact_manifest(str(tmp_path), profiles.E5_MODEL, "int8-arm64")
    (tmp_path / "model.onnx").write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        profiles.artifact_manifest(str(tmp_path), profiles.E5_MODEL, "int8-arm64")


@pytest.mark.parametrize(
    ("setting", "read"),
    [
        ("indexing.chunk_tokenizer_path", profiles.resolve_tokenizer),
        (
            "embedding.onnx_artifact_path",
            lambda path: profiles.artifact_manifest(path, profiles.E5_MODEL, "int8-arm64"),
        ),
        ("embedding.onnx_artifact_path", profiles.variant_identity),
        (
            "embedding.onnx_artifact_path",
            lambda path: Mem2MemConfig(embedding=_quantized_e5(path)),
        ),
    ],
    ids=["tokenizer", "manifest", "identity", "e5-tokenizer"],
)
def test_an_unknown_user_in_a_path_names_its_setting(monkeypatch, setting, read):
    """#4421: the bare "Could not determine home directory." names no setting."""
    real = Path.expanduser

    def no_home(self: Path) -> Path:
        if str(self).startswith("~no-such-user"):
            raise RuntimeError("Could not determine home directory.")
        return real(self)

    monkeypatch.setattr(Path, "expanduser", no_home)
    path = "~no-such-user/bge-int8"
    with pytest.raises(RuntimeError) as excinfo:
        read(path)
    assert str(excinfo.value) == f"{setting} {path}: Could not determine home directory."
