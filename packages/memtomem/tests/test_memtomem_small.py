"""memtomem's own small multilingual embedder as an opt-in ONNX model.

The default suite never needs the weights: it runs the real FastEmbed subclass over a
stand-in ORT session. The last tests run the real model and are opt-in through
``MEMTOMEM_TEST_REAL_SMALL_MODEL=<directory with model.onnx and tokenizer.json>``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from memtomem.config import (
    EmbeddingConfig,
    Mem2MemConfig,
    embedding_policy_fingerprint,
    stored_policy_variant_conflict,
)
from memtomem.embedding import memtomem_small as small
from memtomem.embedding import profiles, readiness
from memtomem.embedding.aliases import approx_size_mb, resolve_embedder_id
from memtomem.errors import EmbeddingError

np = pytest.importorskip("numpy")
pytest.importorskip("fastembed")

_REAL = os.environ.get("MEMTOMEM_TEST_REAL_SMALL_MODEL", "")
_NAME = "memtomem-embed-small"
_FILES = ("model.onnx", "tokenizer.json")


def _config(**fields: Any) -> EmbeddingConfig:
    return EmbeddingConfig(provider="onnx", model=_NAME, **fields)


# -- configuration -----------------------------------------------------------


def test_the_defaults_are_unchanged() -> None:
    assert EmbeddingConfig(provider="onnx").model == "multilingual-e5-small"
    # A policy change here would ask every E5 user to reset the index.
    assert (
        embedding_policy_fingerprint(EmbeddingConfig(provider="onnx"))
        == (
            "onnx:v1:max_sequence_tokens=512"
            ":e5=614241f622f53c4eeff9890bdc4f31cfecc418b3"
            ":tokenizer=0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"  # gitleaks:allow
            ":mean:l2:query-passage:v1"
        )
    )


@pytest.mark.parametrize("model", [_NAME, "MemToMem-Embed-Small"])
def test_every_spelling_gets_the_limits_and_policy(model: str) -> None:
    config = EmbeddingConfig(provider="onnx", model=model)
    assert (config.dimension, config.max_sequence_tokens, config.threads) == (384, 512, 4)
    assert embedding_policy_fingerprint(config) == embedding_policy_fingerprint(_config())
    assert resolve_embedder_id(model) == small.MEMTOMEM_SMALL_MODEL == _NAME
    assert approx_size_mb(_NAME) == 48


def test_another_provider_with_the_same_name_is_left_alone() -> None:
    config = EmbeddingConfig(provider="ollama", model=_NAME, dimension=256)
    assert (config.dimension, embedding_policy_fingerprint(config)) == (256, "ollama:v1")


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"dimension": 768}, "dimension=384"),
        ({"max_sequence_tokens": 1024}, "max_sequence_tokens=512"),
        ({"onnx_variant": "int8-arm64", "onnx_artifact_path": "/x"}, "already quantized"),
    ],
)
def test_a_setting_it_cannot_run_with_is_refused(fields: dict[str, Any], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _config(**fields)


def test_a_directory_is_still_refused_for_other_fp32_models() -> None:
    _config(onnx_artifact_path="/x")
    with pytest.raises(ValueError, match="only used for explicit quantized variants"):
        EmbeddingConfig(provider="onnx", model="multilingual-e5-small", onnx_artifact_path="/x")


@pytest.mark.parametrize("name", _FILES)
def test_new_files_change_the_stored_identity(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    before = embedding_policy_fingerprint(_config())
    assert stored_policy_variant_conflict(before, _config()) is None
    monkeypatch.setitem(small.MEMTOMEM_SMALL_SHA256, name, "0" * 64)
    assert embedding_policy_fingerprint(_config()) != before
    reason = stored_policy_variant_conflict(before, _config())
    assert reason is not None and f"this version's {_NAME} files" in reason


@pytest.mark.parametrize("stored", [None, "none:v1", "onnx:v1:max_sequence_tokens=512"])
def test_reverting_to_vectors_of_unknown_origin_is_refused(stored: str | None) -> None:
    assert stored_policy_variant_conflict(stored, _config()) is not None


def test_the_directory_is_not_part_of_the_identity() -> None:
    """Both files are pinned, so where they lie does not change the vectors."""
    assert embedding_policy_fingerprint(
        _config(onnx_artifact_path="/a")
    ) == embedding_policy_fingerprint(_config(onnx_artifact_path="/b"))


# -- where the files come from -----------------------------------------------


def _write_model(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A working tokenizer and a placeholder graph, pinned in place of the real files."""
    from tokenizers import Tokenizer, models, pre_tokenizers, processors

    words = "query: passage: alpha beta gamma delta".split()
    vocab = {w: i for i, w in enumerate(["<s>", "<pad>", "</s>", "<unk>", *words])}
    tokenizer = Tokenizer(models.WordLevel(vocab, unk_token="<unk>"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tokenizer.post_processor = processors.TemplateProcessing(
        single="<s> $A </s>", special_tokens=[("<s>", 0), ("</s>", 2)]
    )
    root.mkdir(parents=True)
    tokenizer.save(str(root / "tokenizer.json"))
    (root / "model.onnx").write_bytes(b"graph")
    for name in _FILES:
        digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
        monkeypatch.setitem(small.MEMTOMEM_SMALL_SHA256, name, digest)
    return root


@pytest.fixture
def model_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    return _write_model(tmp_path / "model", monkeypatch)


def test_exactly_the_two_shipped_files_are_pinned() -> None:
    assert tuple(small.MEMTOMEM_SMALL_SHA256) == _FILES


def test_the_download_is_pinned_to_a_commit() -> None:
    assert small.MEMTOMEM_SMALL_HUB_REPO == "memtomem/memtomem-embed-small"
    assert re.fullmatch(r"[0-9a-f]{40}", small.MEMTOMEM_SMALL_HUB_REVISION)


@pytest.mark.parametrize("name", _FILES)
def test_a_missing_or_changed_file_is_refused(model_dir: Path, name: str) -> None:
    assert small.memtomem_small_snapshot(str(model_dir)) == model_dir.resolve()
    (model_dir / name).write_bytes(b"something else")
    with pytest.raises(ValueError, match="not the memtomem-embed-small files") as changed:
        small.memtomem_small_snapshot(str(model_dir))
    (model_dir / name).unlink()
    with pytest.raises(ValueError, match=f"has no {name}") as missing:
        small.memtomem_small_snapshot(str(model_dir))
    # Shown to callers as it is, so it must not carry a local path.
    assert str(model_dir) not in f"{changed.value}{missing.value}"


@pytest.mark.skipif(os.name == "nt", reason="needs a named pipe in the file system")
def test_a_pipe_in_place_of_a_file_is_not_opened(model_dir: Path, monkeypatch) -> None:
    """Opening one waits for a writer that never comes."""
    (model_dir / "model.onnx").unlink()
    os.mkfifo(model_dir / "model.onnx")
    monkeypatch.setattr(profiles, "_verify_file", lambda *_: pytest.fail("opened"))
    with pytest.raises(ValueError, match="cannot be read"):
        small.memtomem_small_snapshot(str(model_dir))


def test_without_a_directory_the_files_are_downloaded_and_checked(
    model_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    calls: list[bool] = []

    def snapshot_download(repo: str, *, revision: str, local_files_only: bool, **_: Any) -> str:
        assert (repo, revision) == ("example/repo", "abc")
        calls.append(local_files_only)
        if local_files_only:
            raise FileNotFoundError("not cached")
        return str(model_dir)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setattr(small, "MEMTOMEM_SMALL_HUB_REPO", "example/repo")
    monkeypatch.setattr(small, "MEMTOMEM_SMALL_HUB_REVISION", "abc")
    assert small.memtomem_small_snapshot("") == model_dir
    assert calls == [True, False]
    assert profiles.resolve_tokenizer(small.MEMTOMEM_SMALL_TOKENIZER) == (
        model_dir / "tokenizer.json"
    )
    (model_dir / "model.onnx").write_bytes(b"something else")
    with pytest.raises(ValueError, match="checksum mismatch"):
        small.memtomem_small_snapshot("")


@pytest.mark.parametrize("failure", [OSError, FileNotFoundError, ValueError, ImportError])
async def test_a_failed_download_says_what_to_do_and_shows_no_path(
    tmp_path, monkeypatch, failure: type[Exception]
) -> None:
    def fail(*_: Any) -> Path:
        raise failure(f"{tmp_path}/models--x/snapshots/y/tokenizer.json")

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(profiles, "pinned_snapshot", fail)
    monkeypatch.setattr("onnxruntime.__version__", "1.24.4")
    with pytest.raises(ValueError, match="embedding.onnx_artifact_path") as refused:
        profiles.resolve_tokenizer(small.MEMTOMEM_SMALL_TOKENIZER)
    assert failure.__name__ in str(refused.value) and str(tmp_path) not in str(refused.value)
    assert type(refused.value.__cause__) is failure

    embedder = _embedder("")
    with pytest.raises(EmbeddingError) as unloaded:
        await embedder.embed_query("alpha")
    assert unloaded.value.public_message == embedder._load_error == str(refused.value)
    await embedder.close()


def test_readiness_looks_where_the_loader_does(model_dir, tmp_path, monkeypatch) -> None:
    def present(artifact: Path | str = "") -> bool:
        return readiness.model_snapshot_present(tmp_path, _NAME, str(artifact))

    assert present(model_dir)
    for name in _FILES:
        data = (model_dir / name).read_bytes()
        (model_dir / name).unlink()
        assert not present(model_dir)
        (model_dir / name).write_bytes(data)

    monkeypatch.setattr(readiness, "MEMTOMEM_SMALL_HUB_REPO", "example/repo")
    monkeypatch.setattr(readiness, "MEMTOMEM_SMALL_HUB_REVISION", "abc")
    assert not present()
    snapshot = tmp_path / "models--example--repo" / "snapshots" / "abc"
    snapshot.mkdir(parents=True)
    for name in _FILES:
        (snapshot / name).write_bytes(b"")
    assert present()
    # A configured directory is what loads, whatever the cache holds.
    assert not present(tmp_path / "elsewhere")


@pytest.mark.parametrize("complete", [True, False])
def test_the_readiness_route_reads_the_configured_directory(model_dir, complete: bool) -> None:
    from memtomem.web.routes.system import _component_for

    if not complete:
        (model_dir / "model.onnx").unlink()
    component = _component_for(
        provider="onnx",
        model=_NAME,
        holder=SimpleNamespace(_model=None, _loading=True, _load_error=None),
        enabled=True,
        artifact_path=str(model_dir),
    )
    assert component.cache_present is complete
    assert component.state == "loading"  # Never "downloading": it is local either way.


@pytest.mark.parametrize("cached", [True, False])
def test_the_readiness_route_reports_a_download(tmp_path, monkeypatch, cached: bool) -> None:
    from memtomem.web.routes.system import _component_for

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path))
    if cached:
        repo = "models--" + small.MEMTOMEM_SMALL_HUB_REPO.replace("/", "--")
        snapshot = tmp_path / repo / "snapshots" / small.MEMTOMEM_SMALL_HUB_REVISION
        snapshot.mkdir(parents=True)
        for name in _FILES:
            (snapshot / name).write_bytes(b"")
    component = _component_for(
        provider="onnx",
        model=_NAME,
        holder=SimpleNamespace(_model=None, _loading=True, _load_error=None),
        enabled=True,
        artifact_path="",
    )
    assert component.cache_present is cached
    assert component.state == ("loading" if cached else "downloading")


# -- chunk budget ------------------------------------------------------------


def _full(artifact: str = "", **indexing: Any) -> Mem2MemConfig:
    return Mem2MemConfig(
        embedding={"provider": "onnx", "model": _NAME, "onnx_artifact_path": artifact},
        indexing=indexing,
    )


def test_chunks_are_budgeted_with_its_own_tokenizer(model_dir: Path) -> None:
    from memtomem.chunking.bounded import validate_budget_configuration

    config = _full(str(model_dir))
    e5 = Mem2MemConfig(embedding={"provider": "onnx"})
    for field in profiles.PROFILE_INDEXING_FIELDS:
        if field != "chunk_tokenizer_path":
            assert getattr(config.indexing, field) == getattr(e5.indexing, field), field
    assert config.indexing.chunk_tokenizer_path == str(model_dir.resolve() / "tokenizer.json")
    validate_budget_configuration(config)
    (model_dir / "tokenizer.json").write_text(
        (model_dir / "tokenizer.json").read_text(encoding="utf-8") + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="not the memtomem-embed-small files"):
        validate_budget_configuration(config)


def test_startup_without_a_directory_asks_for_the_published_files(
    model_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.chunking.bounded import validate_budget_configuration

    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        profiles,
        "pinned_snapshot",
        lambda repo, revision, pins, cache: asked.append((repo, revision)) or model_dir,
    )
    validate_budget_configuration(_full())
    assert set(asked) == {(small.MEMTOMEM_SMALL_HUB_REPO, small.MEMTOMEM_SMALL_HUB_REVISION)}


def test_a_foreign_tokenizer_or_prefix_is_refused(model_dir: Path) -> None:
    with pytest.raises(ValueError, match=f"{_NAME} requires its pinned model tokenizer"):
        _full(str(model_dir), chunk_tokenizer_path="/other/tokenizer.json")
    with pytest.raises(ValueError, match=f"{_NAME} chunk_input_prefix"):
        _full(str(model_dir), chunk_input_prefix="")


def test_init_checks_the_directory_and_downloads_nothing(model_dir: Path, monkeypatch) -> None:
    from memtomem.cli.init_cmd import _validate_runtime_embedding_and_budget

    monkeypatch.setattr(profiles, "pinned_snapshot", lambda *_: pytest.fail("downloaded"))
    _validate_runtime_embedding_and_budget(_full(str(model_dir)))
    _validate_runtime_embedding_and_budget(_full())
    (model_dir / "model.onnx").unlink()
    with pytest.raises(ValueError, match="has no model.onnx"):
        _validate_runtime_embedding_and_budget(_full(str(model_dir)))


# -- inference over a stand-in session ---------------------------------------


class _Session:
    """Token states that also depend on the whole run, as the real model's do slightly."""

    def __init__(self, path: str, providers: Any = None, sess_options: Any = None) -> None:
        Path(path).read_bytes()  # As ONNX Runtime does.
        self.options = sess_options
        self.providers = [p if isinstance(p, str) else p[0] for p in providers or []]
        self.feeds: list[dict[str, Any]] = []

    def get_providers(self) -> list[str]:
        return self.providers

    def get_session_options(self) -> Any:
        return self.options

    def get_inputs(self) -> list[Any]:
        return [SimpleNamespace(name=name) for name in ("input_ids", "attention_mask")]

    def get_outputs(self) -> list[Any]:
        return [SimpleNamespace(name="last_hidden_state")]

    def run(self, outputs: list[str] | None, feed: dict[str, Any]) -> list[Any]:
        self.feeds.append(feed)
        ids = feed["input_ids"]
        table = np.random.default_rng(0).normal(size=(64, 384)).astype(np.float32)
        return [table[ids] + 0.01 * ids.size]


@pytest.fixture
def session(model_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from fastembed.common import onnx_model

    monkeypatch.setattr(onnx_model.ort, "InferenceSession", _Session)
    # The stand-in does not depend on the installed runtime, so neither may the tests.
    monkeypatch.setattr("onnxruntime.__version__", "1.24.4")
    return model_dir


def _embedder(root: Path | str, **fields: Any) -> Any:
    from memtomem.embedding.onnx import OnnxEmbedder

    return OnnxEmbedder(_config(onnx_artifact_path=str(root), **fields))


def _seen(embedder: Any) -> list[str]:
    inner = embedder._model.model
    return [
        inner.tokenizer.decode(row.tolist(), skip_special_tokens=False)
        for feed in inner.model.feeds
        for row in feed["input_ids"]
    ]


async def test_each_role_gets_its_own_prefix_and_a_masked_mean(session: Path) -> None:
    embedder = _embedder(session)
    query = np.array(await embedder.embed_query("alpha"))
    await embedder.embed_texts(["alpha"])
    await embedder.embed_probe("delta")
    assert _seen(embedder) == [
        "<s> query: alpha </s>",
        "<s> passage: alpha </s>",
        "<s> passage: delta </s>",
    ]
    ort = embedder._model.model.model
    mean = ort.run(None, ort.feeds[0])[0][0].mean(axis=0)
    np.testing.assert_allclose(query, mean / np.linalg.norm(mean), atol=1e-6)
    assert ort.providers == ["CPUExecutionProvider"]
    await embedder.close()


@pytest.mark.parametrize("batch_size", [1, 8])
async def test_a_vector_never_depends_on_its_neighbours(session: Path, batch_size: int) -> None:
    embedder = _embedder(session, onnx_batch_size=batch_size)
    texts = ["alpha", "beta gamma delta alpha beta", "gamma delta"] * 4
    together = await embedder.embed_texts(texts)
    alone = [(await embedder.embed_texts([text]))[0] for text in texts]
    assert together == alone
    await embedder.close()


async def test_a_large_batch_setting_does_not_hold_up_a_query(session: Path) -> None:
    """A queued query runs between slices, so a slice stays short."""
    embedder = _embedder(session, onnx_batch_size=256)
    slices: list[int] = []
    embed = embedder._embed_sync
    embedder._embed_sync = lambda texts, *args, **kw: (
        slices.append(len(texts)) or embed(texts, *args, **kw)
    )
    await embedder.embed_texts(["alpha"] * 20)
    assert slices == [8, 8, 4]
    await embedder.close()


async def test_an_oversized_passage_is_refused_and_a_query_truncated(session, caplog) -> None:
    embedder = _embedder(session)
    with pytest.raises(EmbeddingError, match=f"{_NAME} input exceeds 512 tokens"):
        await embedder.embed_texts(["alpha " * 600])
    assert len(await embedder.embed_query("alpha " * 600)) == 384
    assert "truncated 1 input(s) to 512 tokens" in caplog.text
    await embedder.close()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"dimension": 768}, "dimension=384"),
        ({"max_sequence_tokens": 0}, "max_sequence_tokens=512"),
    ],
)
async def test_a_load_that_cannot_work_tells_the_caller_why(session, change, message) -> None:
    embedder = _embedder(session)
    for field, value in change.items():
        setattr(embedder._config, field, value)
    with pytest.raises(EmbeddingError, match=message) as refused:
        await embedder.embed_query("alpha")
    assert message in (refused.value.public_message or "")
    assert message in (embedder._load_error or "")
    await embedder.close()


def _store_config(root: Path | str, tmp_path: Path) -> Mem2MemConfig:
    notes = tmp_path / "notes"
    notes.mkdir(exist_ok=True)
    return Mem2MemConfig(
        storage={"sqlite_path": tmp_path / "store.db"},
        indexing={"memory_dirs": [notes]},
        embedding={"provider": "onnx", "model": _NAME, "onnx_artifact_path": str(root)},
    )


async def _open(config: Mem2MemConfig) -> Any:
    from memtomem.runtime import create_components

    return await create_components(config, load_ambient_config=False, entity_backfill=False)


async def _index_one_note(root: Path, tmp_path: Path) -> dict[Any, list[float]]:
    """Index a note with the stand-in model and return its vectors."""
    from memtomem.runtime import close_components

    config = _store_config(root, tmp_path)
    (tmp_path / "notes" / "a.md").write_text("# alpha\n\nbeta gamma\n", encoding="utf-8")
    components = await _open(config)
    try:
        stats = await components.index_engine.index_path(tmp_path / "notes", recursive=True)
        assert (stats.errors, stats.indexed_chunks) == ((), 1)
        ids = [str(chunk) for chunk in stats.new_chunk_ids]
        vectors = await components.storage.get_embeddings_for_chunks(ids)
        assert len(vectors) == 1 and components.storage.embedding_mismatch is None
        return vectors
    finally:
        await close_components(components)


@pytest.mark.parametrize(
    ("installed", "works"), [("1.22.1", False), ("1.23.0", True), ("1.24.4", True), ("2.0.0", True)]
)
async def test_an_old_onnxruntime_is_refused_by_version(
    session, monkeypatch, installed: str, works: bool
) -> None:
    monkeypatch.setattr("onnxruntime.__version__", installed)
    embedder = _embedder(session)
    if works:
        assert len(await embedder.embed_query("alpha")) == 384
    else:
        with pytest.raises(EmbeddingError, match="needs onnxruntime 1.23 or later") as refused:
            await embedder.embed_query("alpha")
        assert installed in (refused.value.public_message or "")
    await embedder.close()


async def test_new_weights_are_not_mixed_into_an_existing_index(
    session: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.runtime import close_components

    before = await _index_one_note(session, tmp_path)
    assert all(any(vector) for vector in before.values())

    (session / "model.onnx").write_bytes(b"newer graph")
    digest = hashlib.sha256(b"newer graph").hexdigest()
    monkeypatch.setitem(small.MEMTOMEM_SMALL_SHA256, "model.onnx", digest)
    (tmp_path / "notes" / "b.md").write_text("# delta\n\nalpha\n", encoding="utf-8")
    components = await _open(_store_config(session, tmp_path))
    try:
        assert components.storage.embedding_mismatch is not None
        stats = await components.index_engine.index_path(tmp_path / "notes", recursive=True)
        assert stats.errors and stats.indexed_chunks == 0
        stamp = await components.storage.read_embedding_stamp_fresh()
        after = await components.storage.get_embeddings_for_chunks([str(key) for key in before])
        assert stamp["vectors"] == 1 and after == before
    finally:
        await close_components(components)


# -- a local directory that cannot be used -----------------------------------


def _break(root: Path, how: str) -> None:
    name, _, change = how.partition(" ")
    if change == "missing":
        (root / name).unlink()
    else:
        (root / name).write_bytes(b"{ not the released file")


_BROKEN = ["model.onnx missing", "model.onnx changed", "tokenizer.json missing"]
_BROKEN += ["tokenizer.json changed"]


@pytest.mark.parametrize("how", _BROKEN)
async def test_startup_refuses_an_unusable_directory(session, tmp_path, how: str) -> None:
    _break(session, how)
    with pytest.raises(ValueError, match="embedding.onnx_artifact_path") as refused:
        await _open(_store_config(session, tmp_path))
    assert str(session) not in str(refused.value)


# -- a reset that could not be followed by a re-index ------------------------


@pytest.fixture
def store(session: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """An index made with earlier weights, and a config file for the current ones."""
    from .helpers import isolate_config_paths, set_home

    asyncio.run(_index_one_note(session, tmp_path))
    db = tmp_path / "store.db"
    with contextlib.closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "UPDATE _memtomem_meta SET value='earlier weights' "
            "WHERE key='embedding_policy_fingerprint'"
        )
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    config_home = isolate_config_paths(monkeypatch, home / ".memtomem")

    def configure(embedding: dict[str, Any] | None = None, **indexing: Any) -> None:
        config = {
            "storage": {"sqlite_path": str(db)},
            "indexing": {"memory_dirs": [str(tmp_path / "notes")], **indexing},
            "embedding": embedding
            or {"provider": "onnx", "model": _NAME, "onnx_artifact_path": str(session)},
        }
        (config_home / "config.json").write_text(json.dumps(config), encoding="utf-8")

    configure()
    return SimpleNamespace(db=db, model=session, configure=configure)


def _contents(db: Path) -> tuple[Any, Any]:
    """Every vector and every metadata row on disk."""
    import sqlite_vec

    with contextlib.closing(sqlite3.connect(db)) as connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        return (
            connection.execute("SELECT * FROM chunks_vec").fetchall(),
            connection.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall(),
        )


def _reset(*extra: str) -> Any:
    from click.testing import CliRunner

    from memtomem.cli import cli

    profiles._verify_file.cache_clear()  # As a new process starts.
    return CliRunner().invoke(cli, ["embedding-reset", "--mode", "apply-current", *extra])


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("model", [_NAME, "multilingual-e5-small"])
def test_a_reset_reads_config_d_as_indexing_does(store, tmp_path, model, read_only) -> None:
    """320 fits only these models' own chunk budget, so a loader that judges the fragment
    without the model drops it, and with it the prefix that indexing then refuses."""
    import memtomem.config

    if model != _NAME:
        store.configure({"provider": "onnx", "model": model})
    fragments = memtomem.config._config_d_path()
    fragments.mkdir(parents=True)
    indexing: dict[str, Any] = {"max_chunk_tokens": 320, "chunk_input_prefix": "query: "}
    if read_only:
        (tmp_path / "ro").mkdir()
        indexing["read_only_memory_dirs"] = [str(tmp_path / "ro")]
    (fragments / "10-chunks.json").write_text(json.dumps({"indexing": indexing}), encoding="utf-8")
    before = _contents(store.db)
    assert before[0]
    result = _reset("--yes")
    assert result.exit_code == 1, result.output
    assert "Error: " in result.output and "chunk_input_prefix" in result.output
    assert _contents(store.db) == before


@pytest.mark.parametrize("extra", ["read_only_memory_dirs", "auto_discover"])
def test_a_reset_keeps_a_fragment_only_this_model_accepts(store, tmp_path, extra: str) -> None:
    """Judged without the model, the fragment was dropped: the read-only roots stopped
    the reset, and without ``auto_discover`` the migration added provider folders."""
    import memtomem.config

    provider_memory = tmp_path / "home" / ".claude" / "projects" / "x" / "memory"
    provider_memory.mkdir(parents=True)
    (provider_memory / "m.md").write_text("# m\n", encoding="utf-8")
    (tmp_path / "ro").mkdir()
    values = {"read_only_memory_dirs": [str(tmp_path / "ro")], "auto_discover": False}
    fragments = memtomem.config._config_d_path()
    fragments.mkdir(parents=True)
    fragment = {"indexing": {"max_chunk_tokens": 320, "auto_discover": False, extra: values[extra]}}
    (fragments / "10-chunks.json").write_text(json.dumps(fragment), encoding="utf-8")
    config_file = memtomem.config._override_path()
    before = config_file.read_bytes()
    result = _reset("--yes")
    assert result.exit_code == 0, result.output
    assert config_file.read_bytes() == before
    assert _contents(store.db)[0] == []


@pytest.mark.parametrize(
    "embedding",
    [
        {"model": _NAME},
        {"model": "bge-m3", "dimension": 1024, "onnx_variant": "int8-arm64"},
    ],
    ids=["small", "bge-m3"],
)
def test_an_unknown_home_in_the_artifact_path_is_a_plain_error(
    store, monkeypatch, embedding: dict[str, Any]
) -> None:
    expanduser = Path.expanduser

    def unknown(self: Path) -> Path:
        if self.parts[:1] == ("~nouser",):
            raise RuntimeError("Could not determine home directory.")
        return expanduser(self)

    monkeypatch.setattr(Path, "expanduser", unknown)
    store.configure({"provider": "onnx", "onnx_artifact_path": "~nouser/m\nx", **embedding})
    before = _contents(store.db)
    result = _reset("--yes")
    assert result.exit_code == 1, result.output
    # One line, although the configured value holds a line break.
    [line] = [line for line in result.output.splitlines() if "~nouser" in line]
    assert line.startswith("Error: embedding.onnx_artifact_path") and "home directory" in line
    assert _contents(store.db) == before


def test_a_rejected_section_is_named_before_a_missing_manifest(store, tmp_path) -> None:
    """The refusal says how to recover; the fallback's manifest error does not."""
    import memtomem.config

    fragments = memtomem.config._config_d_path()
    fragments.mkdir(parents=True)
    fallback = {"provider": "onnx", "model": "bge-m3", "dimension": 1024}
    fallback |= {"onnx_variant": "int8-arm64", "onnx_artifact_path": str(tmp_path / "gone")}
    (fragments / "10-model.json").write_text(json.dumps({"embedding": fallback}), encoding="utf-8")
    store.configure({"max_sequence_tokens": -1, "dimension": -1})
    before = _contents(store.db)
    result = _reset("--yes")
    assert result.exit_code == 1, result.output
    assert "run this command again" in result.output and "manifest" not in result.output
    assert _contents(store.db) == before


def test_a_working_model_still_resets(store) -> None:
    result = _reset("--yes")
    assert result.exit_code == 0, result.output
    vectors, meta = _contents(store.db)
    assert vectors == []
    assert dict(meta)["embedding_policy_fingerprint"] == embedding_policy_fingerprint(_config())


# -- the real model ----------------------------------------------------------

_real = pytest.mark.skipif(
    not _REAL, reason="set MEMTOMEM_TEST_REAL_SMALL_MODEL to the model directory"
)


@_real
async def test_real_model_vectors_do_not_depend_on_the_batch(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    embedder = _embedder(_REAL)
    texts = ["짧은 메모", "The cache keeps keys without a TTL. " * 20, "キャッシュの有効期限"]
    together = np.array(await embedder.embed_texts(texts))
    alone = np.array([(await embedder.embed_texts([text]))[0] for text in texts])
    np.testing.assert_array_equal(together, alone)
    np.testing.assert_allclose(np.linalg.norm(together, axis=1), 1, atol=1e-5)
    await embedder.close()


@_real
async def test_real_model_finds_a_note_by_meaning(tmp_path, monkeypatch) -> None:
    from memtomem.runtime import close_components, create_components

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "backup.md").write_text(
        "# 백업\n\n데이터베이스 백업은 매일 새벽에 실행한다.\n", encoding="utf-8"
    )
    (notes / "lunch.md").write_text("# 점심\n\n금요일 점심은 다 같이 먹는다.\n", encoding="utf-8")
    config = Mem2MemConfig(
        storage={"sqlite_path": tmp_path / "store.db"},
        indexing={"memory_dirs": [notes]},
        embedding={"provider": "onnx", "model": _NAME, "onnx_artifact_path": _REAL},
    )
    components = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        await components.index_engine.index_path(notes, recursive=True)
        # Dense only, and in another language than the note.
        results, stats = await components.search_pipeline.search(
            "When does the database backup run?", top_k=2, rrf_weights=[0.0, 1.0]
        )
        assert stats.dense_error is None
        assert results[0].chunk.metadata.source_file.name == "backup.md"
    finally:
        await close_components(components)
