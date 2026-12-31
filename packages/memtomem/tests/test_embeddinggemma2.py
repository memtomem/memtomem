"""EmbeddingGemma 2 as an opt-in ONNX model.

The default suite never downloads the ~1.1 GB weights. It runs the real FastEmbed
subclass over a stand-in ORT session; the last test runs the real model and is
opt-in through ``MEMTOMEM_TEST_REAL_EMBEDDINGGEMMA2=1``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from memtomem.config import (
    EmbeddingConfig,
    embedding_policy_fingerprint,
    stored_policy_variant_conflict,
)
from memtomem.embedding import embeddinggemma as eg
from memtomem.embedding.readiness import model_snapshot_present
from memtomem.errors import EmbeddingError

from .helpers import set_home

np = pytest.importorskip("numpy")
pytest.importorskip("fastembed")

_REAL = os.environ.get("MEMTOMEM_TEST_REAL_EMBEDDINGGEMMA2") == "1"
_REAL_CACHE = os.environ.get("MEMTOMEM_FASTEMBED_CACHE", "")


def _config(**fields: Any) -> EmbeddingConfig:
    return EmbeddingConfig(provider="onnx", model="embeddinggemma-2", **fields)


# -- configuration -----------------------------------------------------------


@pytest.mark.parametrize(
    "model", ["embeddinggemma-2", "EmbeddingGemma-2", "ONNX-Community/embeddinggemma-2-onnx"]
)
def test_every_spelling_gets_the_dimension_and_policy(model: str) -> None:
    config = EmbeddingConfig(provider="onnx", model=model)
    assert config.dimension == 768
    assert embedding_policy_fingerprint(config) == embedding_policy_fingerprint(_config())


def test_the_ollama_model_of_the_same_name_is_left_alone() -> None:
    config = EmbeddingConfig(provider="ollama", model="embeddinggemma-2", dimension=256)
    assert config.dimension == 256
    assert embedding_policy_fingerprint(config) == "ollama:v1"


def test_a_wrong_dimension_is_refused() -> None:
    with pytest.raises(ValueError, match="embeddinggemma-2 requires dimension=768"):
        _config(dimension=1024)


def test_a_quantized_variant_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="fp32 only"):
        _config(onnx_variant="int8-arm64", onnx_artifact_path=str(tmp_path))


def test_the_policy_names_the_pinned_files_and_prompts() -> None:
    expected = (
        "onnx:v1:max_sequence_tokens=1024"
        ":embeddinggemma2=daa72c51243991dfcaf9f9137d2c573d8f7790c0"
        ":tokenizer=4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4"  # gitleaks:allow
        ":sentence-embedding:l2:retrieval-prompts:v1"
    )
    assert embedding_policy_fingerprint(_config()) == expected
    # A changed prompt changes the vectors, so it needs a new policy version above.
    assert eg.QUERY_PREFIX == "task: search result | query: "
    assert eg.DOCUMENT_PREFIX == "title: none | text: "


@pytest.mark.parametrize("model", ["bge-m3", "all-MiniLM-L6-v2"])
def test_other_models_keep_their_policy(model: str) -> None:
    config = EmbeddingConfig(provider="onnx", model=model, dimension=1024)
    assert embedding_policy_fingerprint(config) == "onnx:v1:max_sequence_tokens=1024"


@pytest.mark.parametrize(
    "stored",
    [
        None,
        "none:v1",
        # What storage init writes for a populated store that never recorded a policy.
        "onnx:v1:max_sequence_tokens=0",
        "onnx:v1:max_sequence_tokens=1024",
        embedding_policy_fingerprint(_config()).replace("daa72c51", "00000000"),
        embedding_policy_fingerprint(_config()).replace("prompts:v1", "prompts:v0"),
    ],
)
def test_reverting_to_vectors_of_unknown_origin_is_refused(stored: str | None) -> None:
    reason = stored_policy_variant_conflict(stored, _config())
    assert reason is not None
    assert (
        "apply_current, which deletes the stored vectors" in reason and "mm index --force" in reason
    )


def test_reverting_to_its_own_vectors_is_allowed() -> None:
    config = _config()
    assert stored_policy_variant_conflict(embedding_policy_fingerprint(config), config) is None


# -- pinned snapshot ---------------------------------------------------------

# Everything the loader opens, spelled out so the manifest cannot shrink unnoticed.
_FILES = (
    "onnx/model.onnx",
    "onnx/model.onnx_data",
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
)


def test_every_file_the_loader_opens_is_pinned() -> None:
    assert set(eg.EMBEDDINGGEMMA2_SHA256) == set(_FILES)


@pytest.fixture
def pins(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Replace the manifest with small files this test can write."""
    files = {name: f"content of {name}".encode() for name in _FILES}
    for name, data in files.items():
        monkeypatch.setitem(eg.EMBEDDINGGEMMA2_SHA256, name, hashlib.sha256(data).hexdigest())
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    return files


def _snapshot_dir(cache: Path) -> Path:
    repo = "models--" + eg.EMBEDDINGGEMMA2_MODEL.replace("/", "--")
    return cache / repo / "snapshots" / eg.EMBEDDINGGEMMA2_REVISION


def _write(snapshot: Path, files: dict[str, bytes]) -> None:
    for name, data in files.items():
        (snapshot / name).parent.mkdir(parents=True, exist_ok=True)
        (snapshot / name).write_bytes(data)


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch, pins: dict[str, bytes]) -> list[bool]:
    """A Hub whose online call fills the snapshot. Records ``local_files_only``."""
    import huggingface_hub

    calls: list[bool] = []

    def snapshot_download(repo: str, *, revision: str, cache_dir: str, **options: Any) -> str:
        assert (repo, revision) == (eg.EMBEDDINGGEMMA2_MODEL, eg.EMBEDDINGGEMMA2_REVISION)
        assert set(pins) <= set(options["allow_patterns"])
        calls.append(options["local_files_only"])
        snapshot = _snapshot_dir(Path(cache_dir))
        if not options["local_files_only"]:
            _write(snapshot, pins)
        elif not snapshot.is_dir():
            raise FileNotFoundError("not cached")
        return str(snapshot)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    return calls


def test_a_complete_cache_is_used_without_going_online(tmp_path, pins, hub) -> None:
    _write(_snapshot_dir(tmp_path), pins)
    assert eg.embeddinggemma2_snapshot(tmp_path) == _snapshot_dir(tmp_path)
    assert hub == [True]


@pytest.mark.parametrize("missing", [None, *_FILES])
def test_an_absent_or_partial_cache_is_completed_online(tmp_path, pins, hub, missing) -> None:
    if missing is not None:
        _write(_snapshot_dir(tmp_path), {k: v for k, v in pins.items() if k != missing})
    eg.embeddinggemma2_snapshot(tmp_path)
    assert hub == [True, False]


def test_offline_never_goes_online(tmp_path, pins, hub, monkeypatch) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(FileNotFoundError):
        eg.embeddinggemma2_snapshot(tmp_path)
    assert hub == [True]


@pytest.mark.parametrize("cached", ["nothing", "one file short"])
def test_an_offline_miss_names_the_repository_and_no_path(
    tmp_path, pins, hub, monkeypatch, cached
) -> None:
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    if cached != "nothing":
        _write(_snapshot_dir(tmp_path), {k: v for k, v in pins.items() if k != _FILES[0]})
    with pytest.raises(FileNotFoundError, match=eg.EMBEDDINGGEMMA2_MODEL) as missed:
        eg.embeddinggemma2_snapshot(tmp_path)
    assert "HF_HUB_OFFLINE is set" in str(missed.value)
    assert str(tmp_path) not in str(missed.value)


def test_a_directory_in_place_of_a_file_is_not_downloaded_again(tmp_path, pins, hub) -> None:
    _write(_snapshot_dir(tmp_path), {k: v for k, v in pins.items() if k != _FILES[0]})
    (_snapshot_dir(tmp_path) / _FILES[0]).mkdir(parents=True)
    with pytest.raises(OSError, match="not a regular file"):
        eg.embeddinggemma2_snapshot(tmp_path)
    assert hub == [True]


@pytest.mark.parametrize("corrupted", _FILES)
def test_a_corrupted_file_is_refused(tmp_path, pins, hub, corrupted) -> None:
    _write(_snapshot_dir(tmp_path), {**pins, corrupted: b"something else"})
    with pytest.raises(ValueError, match="checksum mismatch"):
        eg.embeddinggemma2_snapshot(tmp_path)
    assert hub == [True]


def test_readiness_needs_exactly_the_pinned_files(tmp_path: Path) -> None:
    names = list(_FILES)
    _write(_snapshot_dir(tmp_path / "all"), dict.fromkeys(names, b""))
    assert model_snapshot_present(tmp_path / "all", "embeddinggemma-2")
    for name in names:
        partial = {other: b"" for other in names if other != name}
        _write(_snapshot_dir(tmp_path / hashlib.md5(name.encode()).hexdigest()), partial)
        assert not model_snapshot_present(
            tmp_path / hashlib.md5(name.encode()).hexdigest(), "embeddinggemma-2"
        )


# -- inference over a stand-in session ---------------------------------------


# Spelled out, not read from the module: these are the exported graph's names.
_MODALITY_INPUTS = ("image_features", "video_features", "audio_features")


class _Session:
    """Answers like the exported graph: a pooled output that ignores padding."""

    feeds: list[dict[str, np.ndarray]]

    def __init__(self, path: str, providers: Any = None, sess_options: Any = None) -> None:
        assert Path(path).is_file()
        # ORT refuses external weights that resolve outside the graph's directory.
        weights = Path(path).parent / "model.onnx_data"
        assert weights.resolve().parent == Path(path).resolve().parent
        self.options = sess_options
        self.providers = [p if isinstance(p, str) else p[0] for p in providers or []]
        self.feeds = []

    def get_providers(self) -> list[str]:
        return self.providers

    def get_session_options(self) -> Any:
        return self.options

    def get_inputs(self) -> list[Any]:
        names = ["input_ids", "attention_mask", *_MODALITY_INPUTS]
        return [SimpleNamespace(name=name) for name in names]

    def get_outputs(self) -> list[Any]:
        return [SimpleNamespace(name=n) for n in ("last_hidden_state", "sentence_embedding")]

    def run(self, outputs: list[str] | None, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        assert set(feed) == {item.name for item in self.get_inputs()}
        for name in _MODALITY_INPUTS:
            empty = feed[name]
            assert (empty.shape, empty.dtype) == ((0, 512), np.dtype("float32"))
        self.feeds.append(feed)
        ids, mask = feed["input_ids"], feed["attention_mask"]
        table = np.random.default_rng(0).normal(size=(64, 768)).astype(np.float32)
        hidden = table[ids]
        answers = {
            "last_hidden_state": hidden,
            # Not the mean of the first output, so using that one instead shows.
            "sentence_embedding": 3 * (hidden * mask[..., None]).sum(1)[:, ::-1],
        }
        return [answers[name] for name in outputs or list(answers)]


_WORDS = "task: search result | query: title: none text: alpha beta gamma delta".split()


@pytest.fixture
def snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from fastembed.common import onnx_model
    from tokenizers import Tokenizer, models, pre_tokenizers, processors

    vocab = {
        w: i for i, w in enumerate(["<pad>", "<eos>", "<bos>", "<unk>", *dict.fromkeys(_WORDS)])
    }
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tokenizer.post_processor = processors.TemplateProcessing(
        single="<bos> $A <eos>", special_tokens=[("<bos>", 2), ("<eos>", 1)]
    )
    root = tmp_path / "snapshot"
    (root / "onnx").mkdir(parents=True)
    tokenizer.save(str(root / "tokenizer.json"))
    # As published: no usable length limit, which FastEmbed's own loader refuses.
    (root / "tokenizer_config.json").write_text('{"model_max_length": 1e30, "pad_token": "<pad>"}')
    (root / "config.json").write_text("{}")
    (root / eg.EMBEDDINGGEMMA2_GRAPH).write_bytes(b"graph")
    (root / eg.EMBEDDINGGEMMA2_WEIGHTS).write_bytes(b"weights")
    monkeypatch.setattr(onnx_model.ort, "InferenceSession", _Session)
    monkeypatch.setattr("memtomem.embedding.onnx.embeddinggemma2_snapshot", lambda cache_dir: root)
    return root


@pytest.mark.requires_symlinks
async def test_a_cache_of_symlinks_into_a_sharded_blob_store_loads(
    snapshot: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hub 1.32 and later put the graph and its weights in different blob directories."""
    cached = _snapshot_dir(tmp_path / "cache")
    for name in eg.EMBEDDINGGEMMA2_SHA256:
        digest = hashlib.sha256(name.encode()).hexdigest()
        blob = tmp_path / "cache" / "blobs" / digest[:8] / digest
        blob.parent.mkdir(parents=True)
        blob.write_bytes((snapshot / name).read_bytes())
        (cached / name).parent.mkdir(parents=True, exist_ok=True)
        (cached / name).symlink_to(blob)
    monkeypatch.setattr("memtomem.embedding.onnx.embeddinggemma2_snapshot", lambda _: cached)
    embedder = _embedder()
    assert len(await embedder.embed_query("alpha")) == 768
    await embedder.close()


def _embedder(**fields: Any) -> Any:
    from memtomem.embedding.onnx import OnnxEmbedder

    return OnnxEmbedder(_config(**fields))


def _seen(embedder: Any) -> list[str]:
    inner = embedder._model.model
    feed = inner.model.feeds[-1]
    rows = zip(feed["input_ids"], feed["attention_mask"], strict=True)
    return [inner.tokenizer.decode([i for i, m in zip(*row, strict=True) if m]) for row in rows]


async def test_each_role_gets_its_own_prompt(snapshot: Path) -> None:
    embedder = _embedder()
    await embedder.embed_query("alpha")
    assert _seen(embedder) == ["<bos> task: search result | query: alpha <eos>"]
    await embedder.embed_texts(["alpha", "beta gamma"])
    assert _seen(embedder) == [
        "<bos> title: none | text: alpha <eos>",
        "<bos> title: none | text: beta gamma <eos>",
    ]
    await embedder.embed_probe("delta")
    assert _seen(embedder) == ["<bos> title: none | text: delta <eos>"]
    await embedder.close()


async def test_a_mixed_length_batch_equals_one_by_one(snapshot: Path) -> None:
    embedder = _embedder()
    texts = ["alpha", "beta gamma delta alpha beta", "gamma delta"]
    batch = np.array(await embedder.embed_texts(texts))
    single = np.array([(await embedder.embed_texts([text]))[0] for text in texts])
    assert batch.shape == (3, 768)
    np.testing.assert_allclose(batch, single, atol=1e-6)
    np.testing.assert_allclose(np.linalg.norm(batch, axis=1), 1, atol=1e-6)
    # The pooled output, not an average over the first one.
    hidden = embedder._model.model.model.run(["sentence_embedding"], _last_feed(embedder))[0][0]
    np.testing.assert_allclose(single[-1], hidden / np.linalg.norm(hidden), atol=1e-6)
    await embedder.close()


def _last_feed(embedder: Any) -> dict[str, np.ndarray]:
    return embedder._model.model.model.feeds[-1]


async def test_the_configured_cap_truncates_with_a_warning(snapshot, caplog) -> None:
    embedder = _embedder(max_sequence_tokens=16)
    await embedder.embed_texts(["alpha " * 40])
    assert _last_feed(embedder)["input_ids"].shape == (1, 16)
    assert "truncated 1 input(s) to 16 tokens" in caplog.text
    await embedder.close()


async def test_cap_zero_means_the_model_limit(snapshot: Path) -> None:
    embedder = _embedder(max_sequence_tokens=0)
    await embedder.embed_query("alpha")
    assert embedder._active_max_sequence_tokens == 8192
    await embedder.close()


@pytest.mark.parametrize("arena", [False, True])
async def test_the_arena_setting_reaches_the_session(snapshot: Path, arena: bool) -> None:
    embedder = _embedder(onnx_cpu_mem_arena=arena)
    await embedder.embed_query("alpha")
    assert embedder._model.model.model.options.enable_cpu_mem_arena is arena
    await embedder.close()


async def test_another_registration_of_the_same_id_does_not_matter(snapshot, monkeypatch) -> None:
    from fastembed.common.model_description import ModelSource, PoolingType
    from fastembed.text.custom_text_embedding import CustomTextEmbedding

    monkeypatch.setattr(CustomTextEmbedding, "SUPPORTED_MODELS", [])
    monkeypatch.setattr(CustomTextEmbedding, "POSTPROCESSING_MAPPING", {})
    from fastembed import TextEmbedding

    TextEmbedding.add_custom_model(
        model=eg.EMBEDDINGGEMMA2_MODEL,
        pooling=PoolingType.CLS,
        normalization=False,
        sources=ModelSource(hf=eg.EMBEDDINGGEMMA2_MODEL),
        dim=3,
        model_file="other.onnx",
    )
    first, second = _embedder(), _embedder()
    a, b = await first.embed_query("alpha"), await second.embed_query("alpha")
    assert a == b and len(a) == 768
    await first.close()
    await second.close()


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [("dimension", 384, "dimension=768"), ("onnx_variant", "int8-arm64", "fp32 only")],
)
async def test_a_field_assigned_later_is_refused_before_loading(
    monkeypatch: pytest.MonkeyPatch, field: str, value: Any, message: str
) -> None:
    """Assignment skips the validator, so the loader checks again."""

    def unexpected(cache_dir: Path) -> Path:
        raise AssertionError("the snapshot was requested")

    monkeypatch.setattr("memtomem.embedding.onnx.embeddinggemma2_snapshot", unexpected)
    embedder = _embedder()
    setattr(embedder._config, field, value)
    with pytest.raises(EmbeddingError, match=message):
        await embedder.embed_query("alpha")
    await embedder.close()


def test_the_wizard_offers_it() -> None:
    import click
    from click.testing import CliRunner

    from memtomem.cli import init_cmd
    from memtomem.cli.wizard import run_steps

    state: dict[str, Any] = {}

    @click.command()
    def command() -> None:
        run_steps([init_cmd._step_embedding], state)

    result = CliRunner().invoke(command, [], input="2\n5\n")
    assert result.exit_code == 0, result.output
    assert (state["provider"], state["model"], state["dimension"]) == (
        "onnx",
        "embeddinggemma-2",
        768,
    )
    assert "about 2 GB of memory" in result.output


def _scripted_init(tmp_path: Path, monkeypatch: Any, provider: str, model: str) -> dict[str, Any]:
    from click.testing import CliRunner

    from memtomem.cli.init_cmd import init

    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "memtomem.config._detect_provider_dirs",
        lambda: {"claude-memory": [], "claude-plans": [], "codex": []},
    )
    args = ["--non-interactive", "--preset", "minimal", "--provider", provider, "--model", model]
    args += ["--memory-dir", str(tmp_path / "memories"), "--mcp", "skip"]
    result = CliRunner().invoke(init, args)
    assert result.exit_code == 0, result.output
    data = json.loads((tmp_path / ".memtomem" / "config.json").read_text(encoding="utf-8"))
    return data["embedding"]


@pytest.mark.parametrize(
    "model", ["embeddinggemma-2", "EmbeddingGemma-2", eg.EMBEDDINGGEMMA2_MODEL]
)
def test_scripted_init_writes_its_dimension(tmp_path, monkeypatch, model: str) -> None:
    embedding = _scripted_init(tmp_path, monkeypatch, "onnx", model)
    assert (embedding["model"], embedding["dimension"]) == (model, 768)


def test_scripted_init_does_not_assume_a_dimension_for_ollama(tmp_path, monkeypatch) -> None:
    embedding = _scripted_init(tmp_path, monkeypatch, "ollama", "embeddinggemma-2")
    assert embedding["model"] == "embeddinggemma-2"
    assert embedding["dimension"] != 768


def test_the_documented_exact_chunk_budget_is_accepted(snapshot: Path) -> None:
    from memtomem.chunking.bounded import validate_budget_configuration
    from memtomem.config import Mem2MemConfig

    def config(**indexing: Any) -> Mem2MemConfig:
        return Mem2MemConfig(
            embedding={"provider": "onnx", "model": "embeddinggemma-2"},
            indexing={
                "hard_max_chunk_tokens": 384,
                "chunk_input_prefix": eg.DOCUMENT_PREFIX,
                "chunk_tokenizer_path": str(snapshot / "tokenizer.json"),
                **indexing,
            },
        )

    validate_budget_configuration(config(chunk_model_tokens=1024))
    with pytest.raises(ValueError, match="exceeds ONNX max_sequence_tokens"):
        validate_budget_configuration(config())


# -- the real model ----------------------------------------------------------

# First components from ``google/embeddinggemma-2`` (revision f9972ac22e69), computed
# from the original PyTorch weights with sentence-transformers 6.3.0, not from ONNX.
_GOLDEN = {
    "query": (
        "캐시 만료 정책을 왜 바꿨나요?",
        [0.042279, -0.011063, -0.012499, -0.009458, 0.083421, -0.012625, -0.013723, 0.014528],
    ),
    "document": (
        "세션 캐시의 만료 정책을 volatile-lru로 변경했다. 만료가 없는 키는 지우지 않기 위해서다.",
        [0.025047, -0.0211, -0.011062, -0.016124, 0.052872, 0.018825, -0.022852, 0.018288],
    ),
}


@pytest.mark.skipif(not _REAL, reason="set MEMTOMEM_TEST_REAL_EMBEDDINGGEMMA2=1 (~1.1 GB)")
async def test_real_model_matches_the_original_weights(monkeypatch) -> None:
    if _REAL_CACHE:
        monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", _REAL_CACHE)
    embedder = _embedder()
    query = np.array(await embedder.embed_query(_GOLDEN["query"][0]))
    filler = "짧은 문장"
    document = np.array(await embedder.embed_texts([filler, _GOLDEN["document"][0]]))[1]
    np.testing.assert_allclose(query[:8], _GOLDEN["query"][1], atol=1e-4)
    np.testing.assert_allclose(document[:8], _GOLDEN["document"][1], atol=1e-4)
    assert float(query @ document) == pytest.approx(0.82833, abs=1e-3)
    await embedder.close()


@pytest.mark.skipif(not _REAL, reason="set MEMTOMEM_TEST_REAL_EMBEDDINGGEMMA2=1 (~1.1 GB)")
async def test_real_model_finds_a_note_by_meaning(tmp_path, monkeypatch) -> None:
    from memtomem.config import Mem2MemConfig
    from memtomem.runtime import close_components, create_components

    if _REAL_CACHE:
        monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", _REAL_CACHE)
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "backup.md").write_text(
        "# 백업\n\n데이터베이스 백업은 매일 새벽에 실행한다.\n", encoding="utf-8"
    )
    (notes / "lunch.md").write_text("# 점심\n\n금요일 점심은 다 같이 먹는다.\n", encoding="utf-8")
    config = Mem2MemConfig(
        storage={"sqlite_path": tmp_path / "store.db"},
        indexing={"memory_dirs": [notes]},
        embedding={"provider": "onnx", "model": "embeddinggemma-2"},
    )
    components = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        await components.index_engine.index_path(notes, recursive=True)
        # Dense only, and no word in common with the note.
        results, stats = await components.search_pipeline.search(
            "DB 스냅샷은 언제 뜨나요?", top_k=2, rrf_weights=[0.0, 1.0]
        )
        assert stats.dense_error is None
        assert results[0].chunk.metadata.source_file.name == "backup.md"
        vectors = await components.storage.get_embeddings_for_chunks(
            [str(result.chunk.id) for result in results]
        )
        assert [len(vector) for vector in vectors.values()] == [768, 768]
    finally:
        await close_components(components)
