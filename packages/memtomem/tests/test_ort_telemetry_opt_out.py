"""Importing memtomem and loading ONNX models turns ONNX Runtime telemetry off (#2664)."""

from __future__ import annotations

import json
import subprocess
import sys
import types

import pytest

from _subprocess_env import subprocess_env
from memtomem.config import EmbeddingConfig, RerankConfig
from memtomem.embedding.ort_telemetry import disable_ort_telemetry

_VAR = "ORT_DISABLE_TELEMETRY"

# A child process, so neither this process's environment nor its already
# imported modules can stand in for what the import itself does.
_CHILD = (
    "import json, os, sys\n"
    "import memtomem\n"
    "print(json.dumps({\n"
    f"    'value': os.environ.get({_VAR!r}),\n"
    "    'loaded': sorted(\n"
    "        name for name in ('onnxruntime', 'fastembed', 'sentence_transformers')\n"
    "        if name in sys.modules\n"
    "    ),\n"
    "}))\n"
)


def _import_memtomem(preset: str | None) -> dict:
    env = subprocess_env()
    env.pop(_VAR, None)
    if preset is not None:
        env[_VAR] = preset
    completed = subprocess.run(
        # ``-P``: ``-c`` puts the working directory ahead of PYTHONPATH,
        # which ``subprocess_env()`` starts with this run's source root.
        [sys.executable, "-P", "-c", _CHILD],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return json.loads(completed.stdout)


def test_import_sets_the_switch_when_unset():
    assert _import_memtomem(None)["value"] == "1"


@pytest.mark.parametrize("preset", ["0", "false"])
def test_explicit_value_is_kept(preset):
    assert _import_memtomem(preset)["value"] == preset


def test_import_does_not_load_the_runtime():
    assert _import_memtomem(None)["loaded"] == []


def test_disable_ort_telemetry_calls_onnxruntime(monkeypatch):
    calls: list[str] = []
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.disable_telemetry_events = lambda: calls.append("disabled")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setenv(_VAR, "1")

    disable_ort_telemetry()
    assert calls == ["disabled"]


def test_disable_ort_telemetry_calls_when_env_unset(monkeypatch):
    calls: list[str] = []
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.disable_telemetry_events = lambda: calls.append("disabled")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.delenv(_VAR, raising=False)

    disable_ort_telemetry()
    assert calls == ["disabled"]


@pytest.mark.parametrize("preset", ["0", "false", "FALSE", "no", "off", ""])
def test_disable_ort_telemetry_respects_explicit_opt_in(monkeypatch, preset):
    calls: list[str] = []
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.disable_telemetry_events = lambda: calls.append("disabled")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setenv(_VAR, preset)

    disable_ort_telemetry()
    assert calls == []


def test_disable_ort_telemetry_is_safe_without_onnxruntime(monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    monkeypatch.setenv(_VAR, "1")
    disable_ort_telemetry()


def _onnx_embedder(monkeypatch, tmp_path, text_embedding):
    pytest.importorskip("fastembed")
    from memtomem.embedding import onnx

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr("fastembed.TextEmbedding", text_embedding)
    monkeypatch.setattr(onnx, "_register_custom_models_if_needed", lambda: None)
    monkeypatch.setattr(onnx, "_verify_cpu_mem_arena", lambda *args: None)
    monkeypatch.setattr(onnx, "_configure_tokenizer_limit", lambda *args: (None, None))
    return onnx.OnnxEmbedder(
        EmbeddingConfig(provider="onnx", model="bge-small-en-v1.5", dimension=384)
    )


def _fastembed_reranker(monkeypatch, tmp_path, text_cross_encoder):
    pytest.importorskip("fastembed")
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr("fastembed.rerank.cross_encoder.TextCrossEncoder", text_cross_encoder)
    return FastEmbedReranker(
        RerankConfig(enabled=True, provider="fastembed", model="Xenova/ms-marco-MiniLM-L-6-v2")
    )


def _local_reranker(monkeypatch, tmp_path, cross_encoder):
    from memtomem.search.reranker.local import LocalReranker

    monkeypatch.setenv("SENTENCE_TRANSFORMERS_HOME", str(tmp_path / "st"))
    module = types.ModuleType("sentence_transformers")
    module.CrossEncoder = cross_encoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    return LocalReranker(
        RerankConfig(enabled=True, provider="local", model="cross-encoder/ms-marco-MiniLM-L-6-v2")
    )


def _patch_disable_telemetry_events(monkeypatch, callback) -> None:
    try:
        import onnxruntime
    except ImportError:
        fake_ort = types.ModuleType("onnxruntime")
        fake_ort.disable_telemetry_events = callback  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    else:
        monkeypatch.setattr(onnxruntime, "disable_telemetry_events", callback)


@pytest.mark.parametrize("build", [_onnx_embedder, _fastembed_reranker, _local_reranker])
def test_model_constructor_disables_ort_telemetry_before_session(monkeypatch, tmp_path, build):
    pytest.importorskip("huggingface_hub")
    events: list[str] = []
    _patch_disable_telemetry_events(monkeypatch, lambda: events.append("disable_telemetry"))
    monkeypatch.setenv(_VAR, "1")

    class _Model:
        def __init__(self, *args, **kwargs):
            events.append("construct")

    loaded = build(monkeypatch, tmp_path, _Model)._get_model()
    assert isinstance(loaded, _Model)
    assert events == ["disable_telemetry", "construct"]


@pytest.mark.parametrize("build", [_onnx_embedder, _fastembed_reranker, _local_reranker])
def test_model_constructor_honors_explicit_opt_in(monkeypatch, tmp_path, build):
    pytest.importorskip("huggingface_hub")
    events: list[str] = []
    _patch_disable_telemetry_events(monkeypatch, lambda: events.append("disable_telemetry"))
    monkeypatch.setenv(_VAR, "0")

    class _Model:
        def __init__(self, *args, **kwargs):
            events.append("construct")

    loaded = build(monkeypatch, tmp_path, _Model)._get_model()
    assert isinstance(loaded, _Model)
    assert events == ["construct"]


def test_real_onnxruntime_disable_telemetry_events(monkeypatch):
    ort = pytest.importorskip("onnxruntime")
    assert callable(getattr(ort, "disable_telemetry_events", None))
    monkeypatch.setenv(_VAR, "1")
    disable_ort_telemetry()
