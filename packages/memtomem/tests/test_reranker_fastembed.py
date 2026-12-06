"""Tests for the fastembed cross-encoder reranker provider."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip(
    "fastembed",
    reason="fastembed not installed — install with `pip install memtomem[onnx]`",
)


def test_factory_wires_fastembed_provider() -> None:
    """create_reranker must route provider='fastembed' to FastEmbedReranker."""
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.factory import create_reranker
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = create_reranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )
    assert isinstance(reranker, FastEmbedReranker)


def test_init_does_not_load_model() -> None:
    """FastEmbedReranker must lazy-load (mirrors LocalReranker contract)."""
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )
    assert reranker._model is None


@pytest.mark.asyncio
async def test_empty_results_skips_model_load() -> None:
    """Empty input must short-circuit before touching the model."""
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )
    assert await reranker.rerank("query", [], top_k=5) == []
    assert reranker._model is None


@pytest.mark.asyncio
async def test_unknown_model_error_surfaces_supported_hint() -> None:
    """Misconfigured model names must produce a helpful ValueError at rerank
    time — setup/config errors carry actionable hints, they should not be
    swallowed by the graceful-degrade path."""
    from pathlib import Path
    from uuid import uuid4

    from memtomem.config import RerankConfig
    from memtomem.models import Chunk, ChunkMetadata, SearchResult
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="nonexistent/definitely-not-a-real-model",
        )
    )
    chunk = Chunk(
        content="any content",
        metadata=ChunkMetadata(source_file=Path("test.md")),
        id=uuid4(),
        embedding=[],
    )
    candidate = SearchResult(chunk=chunk, score=1.0, rank=1, source="fused")

    with pytest.raises(ValueError) as excinfo:
        await reranker.rerank("query", [candidate], top_k=5)

    msg = str(excinfo.value)
    assert "not supported" in msg
    assert "Xenova/ms-marco-MiniLM-L-6-v2" in msg
    assert "jinaai/jina-reranker-v2-base-multilingual" in msg
    assert (
        "For Korean/Chinese/Japanese try 'onnx-community/gte-multilingual-reranker-base' "
        "(341 MB, registered by memtomem)"
    ) in msg
    assert "add_custom_model" in msg


async def test_close_releases_model_and_refuses_reuse() -> None:
    """close() releases the cached model AND further use raises (#1778) —
    a closed instance must not silently re-download/re-init the model.
    (Supersedes the pre-#1778 "can be reused" contract, which no caller
    ever relied on.)"""
    from pathlib import Path
    from uuid import uuid4

    from memtomem.config import RerankConfig
    from memtomem.models import Chunk, ChunkMetadata, SearchResult
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )

    class _FakeModel:
        def rerank(self, query, documents):
            return [0.5] * len(documents)

    chunk = Chunk(
        content="any content",
        metadata=ChunkMetadata(source_file=Path("test.md")),
        id=uuid4(),
        embedding=[],
    )
    candidate = SearchResult(chunk=chunk, score=1.0, rank=1, source="fused")

    # Positive control: the same instance reranks successfully pre-close.
    reranker._model = _FakeModel()
    reranked = await reranker.rerank("query", [candidate], top_k=5)
    assert reranked[0].source == "reranked"

    await reranker.close()
    assert reranker._model is None

    with pytest.raises(RuntimeError, match="closed"):
        reranker._get_model()

    # rerank() degrades through its own except-Exception fallback: the
    # original candidates come back untouched, and no model reload happens.
    fallback = await reranker.rerank("query", [candidate], top_k=5)
    assert [r.chunk.id for r in fallback] == [candidate.chunk.id]
    assert fallback[0].source == "fused"
    assert reranker._model is None

    await reranker.close()  # idempotent


def test_close_landing_at_lock_acquisition_refuses_load() -> None:
    """A loader thread can pass the outer _closed guard, then lose the race
    to a concurrent close() before acquiring _load_lock; the re-check under
    the lock must refuse the load (#1778 review). The interleaving is pinned
    deterministically: a lock wrapper flips _closed at the exact acquisition
    point instead of racing real threads."""
    import threading

    from memtomem.config import RerankConfig
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )

    class _CloseOnAcquire:
        def __init__(self) -> None:
            self._inner = threading.Lock()

        def __enter__(self):
            reranker._closed = True  # the concurrent close() lands here
            return self._inner.__enter__()

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

    reranker._load_lock = _CloseOnAcquire()  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="closed"):
        reranker._get_model()
    assert reranker._model is None  # no model resurrected onto the closed instance


async def test_close_during_construction_does_not_publish_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close() landing while the model constructor is in flight (a
    wall-clock-wide window — construction takes seconds) must not leave the
    finished model published on the closed instance (#1780 codex review).
    The real async close() runs mid-construction, gated by events."""
    import asyncio
    import threading

    from memtomem.config import RerankConfig
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    entered = threading.Event()
    release = threading.Event()

    class _PausingModel:
        def __init__(self, model_name: str, cache_dir: str) -> None:
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr("fastembed.rerank.cross_encoder.TextCrossEncoder", _PausingModel)

    reranker = FastEmbedReranker(
        RerankConfig(
            enabled=True,
            provider="fastembed",
            model="Xenova/ms-marco-MiniLM-L-6-v2",
        )
    )

    errors: list[BaseException] = []

    def load() -> None:
        try:
            reranker._get_model()
        except RuntimeError as exc:
            errors.append(exc)

    loader = threading.Thread(target=load)
    loader.start()
    assert await asyncio.to_thread(entered.wait, 5)  # constructor is in flight

    await reranker.close()  # lands mid-construction

    release.set()
    await asyncio.to_thread(loader.join, 5)
    assert not loader.is_alive()

    assert reranker._model is None  # the finished model was not published
    assert errors and "closed" in str(errors[0])


# -- memtomem-registered rerankers (#2650) -----------------------------------

GTE = "onnx-community/gte-multilingual-reranker-base"


@pytest.fixture
def custom_registry(monkeypatch: pytest.MonkeyPatch) -> list:
    """An empty fastembed custom-reranker registry for one test.

    fastembed keeps custom entries in a class-level list for the life of the
    process, so without this an earlier registration would satisfy the test.
    """
    from fastembed.rerank.cross_encoder.custom_text_cross_encoder import (
        CustomTextCrossEncoder,
    )

    registry: list = []
    monkeypatch.setattr(CustomTextCrossEncoder, "SUPPORTED_MODELS", registry)
    return registry


def test_registration_adds_gte_int8_export(custom_registry: list) -> None:
    from memtomem.search.reranker.fastembed import ensure_custom_reranker_registered

    ensure_custom_reranker_registered(GTE)

    assert [d.model for d in custom_registry] == [GTE]
    assert custom_registry[0].model_file == "onnx/model_int8.onnx"
    assert custom_registry[0].sources.hf == GTE
    # The export repository declares no license, so the catalog entry claims
    # none; the description keeps the base model's license apart from it.
    assert custom_registry[0].license == ""
    assert custom_registry[0].description == (
        "INT8 export of Alibaba-NLP/gte-multilingual-reranker-base. Base model: "
        "Apache-2.0. The onnx-community export repository declares no license."
    )


def test_registration_is_idempotent_and_case_insensitive(custom_registry: list) -> None:
    from memtomem.search.reranker.fastembed import ensure_custom_reranker_registered

    ensure_custom_reranker_registered(GTE)
    ensure_custom_reranker_registered(GTE)
    ensure_custom_reranker_registered(GTE.upper())

    assert [d.model for d in custom_registry] == [GTE]


def test_registration_leaves_other_ids_untouched(
    custom_registry: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Built-in and unknown ids never reach fastembed's catalog."""
    from fastembed.rerank.cross_encoder.text_cross_encoder import TextCrossEncoder

    from memtomem.search.reranker.fastembed import ensure_custom_reranker_registered

    def _refuse(*args, **kwargs):
        raise AssertionError("fastembed catalog touched")

    monkeypatch.setattr(TextCrossEncoder, "list_supported_models", _refuse)
    monkeypatch.setattr(TextCrossEncoder, "add_custom_model", _refuse)

    ensure_custom_reranker_registered("Xenova/ms-marco-MiniLM-L-6-v2")
    ensure_custom_reranker_registered("nonexistent/definitely-not-a-real-model")

    assert custom_registry == []


@pytest.mark.parametrize("graph", ["onnx/model_int8.onnx", "onnx/model.onnx"])
def test_registration_checks_an_existing_entry(custom_registry: list, graph: str) -> None:
    from fastembed.common.model_description import BaseModelDescription, ModelSource

    from memtomem.search.reranker.fastembed import ensure_custom_reranker_registered

    existing = BaseModelDescription(
        model=GTE,
        sources=ModelSource(hf="someone/else"),
        model_file=graph,
        description="",
        license="",
        size_in_GB=1.0,
    )
    custom_registry.append(existing)

    if graph == "onnx/model_int8.onnx":
        ensure_custom_reranker_registered(GTE)
    else:
        with pytest.raises(RuntimeError, match="pinned export"):
            ensure_custom_reranker_registered(GTE)

    assert custom_registry == [existing]


def test_concurrent_registration_adds_once(custom_registry: list) -> None:
    import threading

    from memtomem.search.reranker.fastembed import ensure_custom_reranker_registered

    start = threading.Barrier(8)
    errors: list[BaseException] = []

    def _register() -> None:
        start.wait()
        try:
            ensure_custom_reranker_registered(GTE)
        except BaseException as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=_register) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    assert errors == []
    assert [d.model for d in custom_registry] == [GTE]


GTE_REVISION = "ee64367e35a2db0da46bb6497e13a18f8bd585cb"
GTE_FILES = (
    "onnx/model_int8.onnx",
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
)


@pytest.fixture
def gte_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from memtomem.embedding import gte_reranker

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path))
    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "other"))
    snapshot = tmp_path / ("models--" + GTE.replace("/", "--")) / "snapshots" / GTE_REVISION
    assert set(gte_reranker.GTE_SHA256) == set(GTE_FILES)
    for name in GTE_FILES:
        path = snapshot / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
        monkeypatch.setitem(
            gte_reranker.GTE_SHA256, name, hashlib.sha256(name.encode()).hexdigest()
        )
    return snapshot


@pytest.mark.parametrize("offline", [False, True])
def test_get_model_loads_reviewed_snapshot(
    custom_registry: list,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gte_cache: Path,
    offline: bool,
) -> None:
    from huggingface_hub import constants, snapshot_download

    import memtomem.search.reranker.fastembed as fe_mod
    from memtomem.config import RerankConfig

    if offline:
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    else:
        monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    requested = []

    def download(repo, **kwargs):
        assert constants.HF_HUB_DISABLE_TELEMETRY
        assert repo == GTE and kwargs["revision"] == GTE_REVISION
        assert kwargs["cache_dir"] == str(tmp_path)
        assert kwargs["local_files_only"] is True
        requested.append(set(kwargs["allow_patterns"]))
        return snapshot_download(repo, **kwargs)

    def construct(model_name, cache_dir, specific_model_path):
        assert model_name == GTE.upper() and cache_dir == str(tmp_path)
        assert specific_model_path == str(gte_cache)
        assert [d.model for d in custom_registry] == [GTE]
        return object()

    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    monkeypatch.setattr("fastembed.rerank.cross_encoder.TextCrossEncoder", construct)
    reranker = fe_mod.FastEmbedReranker(RerankConfig(enabled=True, model=GTE.upper()))
    try:
        assert reranker._get_model() is reranker._get_model()
    finally:
        reranker._close_sync()

    assert requested == [set(GTE_FILES)]


@pytest.mark.parametrize("cache_miss", ["missing snapshot", "missing tokenizer"])
@pytest.mark.parametrize("offline", [False, True])
def test_gte_cache_miss_respects_offline_mode(
    gte_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cache_miss: str, offline: bool
) -> None:
    from huggingface_hub import snapshot_download

    from memtomem.embedding.gte_reranker import gte_reranker_snapshot

    monkeypatch.setenv("HF_HUB_OFFLINE", "1" if offline else "0")
    missing = gte_cache if cache_miss == "missing snapshot" else gte_cache / "tokenizer.json"
    moved = missing.rename(tmp_path / "withheld")
    calls = []

    def download(repo, **kwargs):
        assert (repo, kwargs["revision"], kwargs["cache_dir"]) == (GTE, GTE_REVISION, str(tmp_path))
        local_only = kwargs["local_files_only"]
        calls.append(local_only)
        if local_only:
            return snapshot_download(repo, **kwargs)
        assert set(kwargs["allow_patterns"]) == {
            *GTE_FILES,
            "README.md",
            "LICENSE*",
            "NOTICE*",
            "COPYING*",
        }
        moved.rename(missing)
        return str(gte_cache)

    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    if offline:
        with pytest.raises(FileNotFoundError):
            gte_reranker_snapshot(tmp_path)
        assert calls == [True]
    else:
        assert gte_reranker_snapshot(tmp_path) == gte_cache
        assert calls == [True, False]


def test_gte_checksum_mismatch_does_not_trigger_a_download(
    gte_cache: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.embedding.gte_reranker import gte_reranker_snapshot

    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    (gte_cache / "config.json").write_bytes(b"corrupt")
    download = Mock(return_value=str(gte_cache))
    monkeypatch.setattr("huggingface_hub.snapshot_download", download)
    with pytest.raises(OSError, match="Checksum mismatch.*config.json"):
        gte_reranker_snapshot(tmp_path)
    download.assert_called_once()
    assert download.call_args.kwargs["local_files_only"] is True


@pytest.mark.parametrize("failure", ["wrong revision", "missing graph", *GTE_FILES])
async def test_bad_gte_snapshot_keeps_fused_order(
    gte_cache: Path, monkeypatch, failure: str
) -> None:
    from memtomem.config import RerankConfig
    from memtomem.models import Chunk, ChunkMetadata, SearchResult
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    if failure == "wrong revision":
        gte_cache.rename(gte_cache.with_name("0" * 40))
    elif failure == "missing graph":
        (gte_cache / "onnx/model_int8.onnx").unlink()
    else:
        (gte_cache / failure).write_bytes(b"x" * len(failure))
    constructor = Mock()
    monkeypatch.setattr("fastembed.rerank.cross_encoder.TextCrossEncoder", constructor)
    reranker = FastEmbedReranker(RerankConfig(enabled=True, model=GTE))
    results = [
        SearchResult(
            chunk=Chunk(content=name, metadata=ChunkMetadata(source_file=Path(name))),
            score=1.0 / rank,
            rank=rank,
            source="fused",
        )
        for rank, name in enumerate(["a.md", "b.md", "c.md"], 1)
    ]
    try:
        assert await reranker.rerank("query", results, top_k=2) == results[:2]
        constructor.assert_not_called()
        assert reranker._model is None and reranker._load_error and not reranker._loading
        if failure in GTE_FILES:
            assert "Checksum mismatch" in reranker._load_error and failure in reranker._load_error
    finally:
        await reranker.close()


def test_registration_checks_and_adds_under_the_lock(
    custom_registry: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent loaders cannot both see gte missing and both add it."""
    from fastembed.rerank.cross_encoder.text_cross_encoder import TextCrossEncoder

    import memtomem.search.reranker.fastembed as fe_mod

    held: list[tuple[str, bool]] = []
    real_list = TextCrossEncoder.list_supported_models
    real_add = TextCrossEncoder.add_custom_model

    def _list(*args, **kwargs):
        held.append(("list", fe_mod._CUSTOM_RERANKERS_LOCK.locked()))
        return real_list(*args, **kwargs)

    def _add(*args, **kwargs):
        held.append(("add", fe_mod._CUSTOM_RERANKERS_LOCK.locked()))
        return real_add(*args, **kwargs)

    monkeypatch.setattr(TextCrossEncoder, "list_supported_models", _list)
    monkeypatch.setattr(TextCrossEncoder, "add_custom_model", _add)

    fe_mod.ensure_custom_reranker_registered(GTE)

    assert held == [("list", True), ("add", True)]
