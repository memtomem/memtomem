"""``mm init`` keeps a configured ONNX model unless the user names another.

A preset, or ``--provider onnx`` alone, brings a model with it. Writing that model over
the configured one leaves the store with vectors of the old model, and the next question
of the wizard offers to delete them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import click
import pytest
from click.testing import CliRunner, Result

from memtomem.cli import init_cmd

from .test_init_embedding_switch_next_steps import _store_state

pytest.importorskip("fastembed")

BGE = {
    "provider": "onnx",
    "model": "bge-m3",
    "dimension": 1024,
    # Settings the wizard never asks about; the token cap shapes the vectors too.
    "max_sequence_tokens": 2048,
    "threads": 3,
}
SCRIPTED = ["--non-interactive", "--mcp", "skip"]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".memtomem").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.chdir(home)
    monkeypatch.setattr(init_cmd, "_isatty", lambda: True)
    return home


def _save(home: Path, **sections: Any) -> None:
    (home / ".memtomem/config.json").write_text(json.dumps(sections), encoding="utf-8")


def _saved(home: Path) -> dict[str, Any]:
    return json.loads((home / ".memtomem/config.json").read_text(encoding="utf-8"))


def _init(home: Path, *args: str, answers: str | None = None) -> Result:
    if answers is None:
        args = (*SCRIPTED, "--memory-dir", str(home / "notes"), *args)
    result = CliRunner().invoke(init_cmd.init, list(args), input=answers)
    assert result.exit_code == 0, result.output
    return result


def _seed(home: Path, model: str, dimension: int, *, vector: bool = True, **settings: Any) -> Path:
    """A store holding one chunk, as an earlier install left it."""
    from memtomem.config import EmbeddingConfig, StorageConfig, embedding_policy_fingerprint
    from memtomem.models import Chunk, ChunkMetadata
    from memtomem.storage.sqlite_backend import SqliteBackend

    path = home / ".memtomem/memtomem.db"
    provider = "onnx" if model else "none"
    config = EmbeddingConfig(provider=provider, model=model, dimension=dimension, **settings)

    async def seed() -> None:
        storage = SqliteBackend(
            StorageConfig(sqlite_path=path),
            dimension=dimension,
            embedding_provider=provider,
            embedding_model=model,
            embedding_policy_fingerprint=embedding_policy_fingerprint(config),
            embedding_max_sequence_tokens=config.max_sequence_tokens,
        )
        await storage.initialize()
        chunk = Chunk(
            content="a note",
            metadata=ChunkMetadata(source_file=Path("/n/a.md"), namespace="default"),
            content_hash="h",
            embedding=[0.1] * dimension if vector else None,
        )
        await storage.upsert_chunks([chunk])
        await storage.close()

    asyncio.run(seed())
    return path


def _stored_model(path: Path) -> str:
    with sqlite3.connect(path) as db:
        row = db.execute("SELECT value FROM _memtomem_meta WHERE key='embedding_model'").fetchone()
    return row[0]


def _assert_opens_unharmed() -> None:
    """The next process finds the vector and no mismatch, with the config now on disk."""
    mismatch, coverage = _store_state()
    assert mismatch is None
    assert (coverage["total"], coverage["with_dense"]) == (1, 1)


@pytest.mark.parametrize("fresh", [(), ("--fresh",)], ids=["", "fresh"])
@pytest.mark.parametrize(
    "args",
    [
        ("--preset", "english"),
        ("--preset", "korean"),
        ("--provider", "onnx"),
        ("--preset", "english", "--provider", "onnx"),
        ("--preset", "english", "--model", " "),
    ],
    ids=" ".join,
)
def test_a_model_nobody_named_changes_no_embedding_setting(home, args, fresh) -> None:
    _seed(home, "bge-m3", 1024, max_sequence_tokens=2048)
    _save(home, embedding=BGE)
    result = _init(home, *args, *fresh)
    assert _saved(home)["embedding"] == BGE
    _assert_opens_unharmed()
    assert "mm init --provider onnx --model <name>" in result.output
    assert "Kept the configured embedding model: bge-m3 (1024d)" in result.output
    assert "onnx/bge-m3 (1024d)" in result.output


def test_quantized_weights_are_kept(home, monkeypatch) -> None:
    from memtomem.embedding import profiles

    weights = home / "weights"
    weights.mkdir()
    files = {"model.onnx": b"m", "tokenizer.json": b"t"}
    for name, content in files.items():
        (weights / name).write_bytes(content)
    manifest = {
        "schema": 1,
        "model": "BAAI/bge-m3",
        "precision": "int8",
        "variant": "int8-arm64",
        "files": {name: hashlib.sha256(content).hexdigest() for name, content in files.items()},
    }
    (weights / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(profiles.platform, "machine", lambda: "arm64")
    quantized = {"onnx_variant": "int8-arm64", "onnx_artifact_path": str(weights)}
    embedding = {"provider": "onnx", "model": "bge-m3", "dimension": 1024, **quantized}
    _seed(home, "bge-m3", 1024, **quantized)
    _save(home, embedding=embedding)
    _init(home, "--preset", "english", "--fresh")
    assert _saved(home)["embedding"] == embedding
    _assert_opens_unharmed()


def test_the_other_settings_of_the_preset_are_still_saved(home) -> None:
    _save(home, embedding=BGE, search={"default_top_k": 3}, mmr={"enabled": True})
    _init(home, "--preset", "english", "--fresh")
    saved = _saved(home)
    assert saved["search"]["default_top_k"] == 10
    assert "mmr" not in saved


def test_the_model_is_kept_when_the_preset_moves_to_another_one(home, monkeypatch) -> None:
    from dataclasses import replace

    spec = init_cmd.PRESETS["english"]
    monkeypatch.setitem(init_cmd.PRESETS, "english", replace(spec, model="memtomem-embed-small"))
    path = _seed(home, "multilingual-e5-small", 384)
    embedding = {"provider": "onnx", "model": "multilingual-e5-small", "dimension": 384}
    _save(home, embedding=embedding)
    result = _init(home, "--preset", "english")
    assert _saved(home)["embedding"] == embedding
    assert "mismatch" not in result.output
    assert _stored_model(path) == "multilingual-e5-small"


def test_an_onnx_config_without_a_model_stays_without_one(home) -> None:
    _save(home, embedding={"provider": "onnx"})
    result = _init(home, "--preset", "english")
    assert _saved(home)["embedding"] == {"provider": "onnx"}
    # The preset names the same model that an empty one selects.
    assert "Kept the configured" not in result.output


def test_settings_beside_the_model_of_the_preset_are_kept_without_a_notice(home) -> None:
    model = init_cmd.PRESETS["english"].model
    embedding = {"provider": "onnx", "model": model, "dimension": 384, "threads": 3}
    _save(home, embedding=embedding)
    result = _init(home, "--preset", "english", "--fresh")
    assert _saved(home)["embedding"] == embedding
    assert "Kept the configured" not in result.output


def test_a_provider_that_cannot_load_is_repaired(home) -> None:
    _save(home, embedding={**BGE, "provider": " onnx "})
    _init(home, "--preset", "english", "--fresh")
    assert _saved(home)["embedding"]["provider"] == "onnx"


def test_a_named_model_replaces_the_configured_one(home) -> None:
    _save(home, embedding=BGE)
    _init(home, "--provider", "onnx", "--model", "multilingual-e5-small", "--fresh")
    embedding = _saved(home)["embedding"]
    assert (embedding["model"], embedding["dimension"]) == ("multilingual-e5-small", 384)
    assert "max_sequence_tokens" not in embedding


def test_an_api_key_is_saved_beside_a_kept_model(home) -> None:
    _save(home, embedding=BGE)
    _init(home, "--preset", "english", "--api-key", "k")
    assert _saved(home)["embedding"] == {**BGE, "api_key": "k"}


def test_a_model_from_a_fragment_is_kept_and_not_copied(home) -> None:
    (home / ".memtomem/config.d").mkdir()
    (home / ".memtomem/config.d/m.json").write_text(json.dumps({"embedding": BGE}))
    _init(home, "--preset", "english")
    assert "embedding" not in _saved(home)


def test_a_malformed_section_beside_a_fragment_is_backed_up_and_dropped(home) -> None:
    (home / ".memtomem/config.d").mkdir()
    (home / ".memtomem/config.d/m.json").write_text(json.dumps({"embedding": BGE}))
    _save(home, embedding=5)
    _init(home, "--preset", "english")
    assert "embedding" not in _saved(home)
    [backup] = (home / ".memtomem").glob("config.json.bak-*")
    assert json.loads(backup.read_text(encoding="utf-8")) == {"embedding": 5}


def test_an_unrelated_invalid_section_does_not_end_the_protection(home) -> None:
    _save(home, embedding=BGE, indexing={"max_chunk_tokens": -5})
    _init(home, "--preset", "english", "--fresh")
    assert _saved(home)["embedding"] == BGE


def test_the_environment_alone_is_no_configured_model(home, monkeypatch) -> None:
    """Another process may start without the variable, so the file needs its own values."""
    monkeypatch.setenv("MEMTOMEM_EMBEDDING__PROVIDER", "onnx")
    _init(home, "--preset", "english")
    assert _saved(home)["embedding"]["model"] == init_cmd.PRESETS["english"].model


@pytest.mark.parametrize("embedding", [None, {"provider": "none"}, {"provider": "openai"}])
def test_a_preset_still_turns_onnx_on(home, embedding) -> None:
    _save(home, **({"embedding": embedding} if embedding else {}))
    _init(home, "--preset", "english")
    saved = _saved(home)["embedding"]
    assert (saved["provider"], saved["model"]) == ("onnx", init_cmd.PRESETS["english"].model)


def test_a_blank_model_of_another_provider_stays_blank(home) -> None:
    state: dict[str, Any] = {}
    init_cmd._apply_preset(state, "english")
    flags = dict.fromkeys(
        ("tokenizer", "memory_dir", "db_path", "namespace", "top_k", "api_key", "mcp_mode")
    )
    init_cmd._override_from_flags(
        state, provider="ollama", model="", auto_ns=False, decay=False, **flags
    )
    assert state["model"] == ""


def test_the_decision_uses_what_the_file_holds_when_it_is_saved(home, monkeypatch) -> None:
    """Another process may write the model while the wizard is asking."""
    _save(home, embedding={"provider": "none"})
    read = init_cmd._read_init_base

    def read_after_another_writer(path: Path):
        _save(home, embedding=BGE)
        return read(path)

    monkeypatch.setattr(init_cmd, "_read_init_base", read_after_another_writer)
    _init(home, "--preset", "english")
    assert _saved(home)["embedding"] == BGE


# -- the question that deletes vectors ----------------------------------------

# The picker's English preset, then the memory directory, provider folders and MCP; the
# last line answers the reset question.
PICKER = "2\n{notes}\ny\n3\n{answer}\n"


def _spy_on_reset(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    defaults: list[object] = []
    confirm = click.confirm

    def spy(text: str, *args: Any, **kwargs: Any) -> bool:
        if "vector index now?" in text:
            defaults.append(kwargs["default"])
        return confirm(text, *args, **kwargs)

    monkeypatch.setattr(click, "confirm", spy)
    return defaults


def test_enter_deletes_nothing_when_the_config_was_lost(home, monkeypatch) -> None:
    path = _seed(home, "bge-m3", 1024)
    defaults = _spy_on_reset(monkeypatch)
    _init(home, answers=PICKER.format(notes=home / "notes", answer=""))
    assert defaults == [False]
    assert _stored_model(path) == "bge-m3"


def test_enter_still_resets_for_a_named_model(home, monkeypatch) -> None:
    path = _seed(home, "bge-m3", 1024)
    _save(home, embedding={"provider": "onnx", "model": "bge-m3", "dimension": 1024})
    defaults = _spy_on_reset(monkeypatch)
    answers = PICKER.format(notes=home / "notes", answer="")
    _init(home, "--model", "multilingual-e5-small", answers=answers)
    assert defaults == [True]
    assert _stored_model(path) == "multilingual-e5-small"


def test_enter_still_adds_vectors_to_a_keyword_store(home, monkeypatch) -> None:
    path = _seed(home, "", 0, vector=False)
    defaults = _spy_on_reset(monkeypatch)
    _init(home, answers=PICKER.format(notes=home / "notes", answer=""))
    assert defaults == [True]
    assert _stored_model(path) == init_cmd.PRESETS["english"].model


def test_enter_spares_vectors_that_the_recorded_dimension_denies(home, monkeypatch) -> None:
    path = _seed(home, "bge-m3", 1024)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE _memtomem_meta SET value='0' WHERE key='embedding_dimension'")
    defaults = _spy_on_reset(monkeypatch)
    _init(home, answers=PICKER.format(notes=home / "notes", answer=""))
    assert defaults == [False]


def test_the_picker_keeps_the_model_and_asks_nothing(home, monkeypatch) -> None:
    path = _seed(home, "bge-m3", 1024)
    embedding = {"provider": "onnx", "model": "bge-m3", "dimension": 1024}
    _save(home, embedding=embedding)
    defaults = _spy_on_reset(monkeypatch)
    _init(home, answers=PICKER.format(notes=home / "notes", answer=""))
    assert defaults == []
    assert (_saved(home)["embedding"], _stored_model(path)) == (embedding, "bge-m3")
    _assert_opens_unharmed()


def test_going_back_to_another_preset_keeps_the_model(home) -> None:
    _save(home, embedding=BGE)
    _init(home, answers=f"3\nb\n2\n{home / 'notes'}\ny\n3\n")
    assert _saved(home)["embedding"] == BGE


def test_enter_does_not_reset_an_empty_store_that_can_hold_vectors(home, monkeypatch) -> None:
    """Another process can add vectors to it while the question waits."""
    path = _seed(home, "bge-m3", 1024)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM chunks")
    defaults = _spy_on_reset(monkeypatch)
    _init(home, answers=PICKER.format(notes=home / "notes", answer=""))
    assert defaults == [False]


# -- Advanced ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("configured", "answer", "model", "named"),
    [
        (None, "", "multilingual-e5-small", False),
        (None, "3", "bge-m3", True),
        ("memtomem-embed-small", "", "memtomem-embed-small", False),
        ("memtomem-embed-small", "4", "multilingual-e5-small", True),
    ],
)
def test_enter_in_advanced_keeps_the_configured_model(
    home, monkeypatch, configured, answer, model, named
) -> None:
    if configured:
        _save(home, embedding={"provider": "onnx", "model": configured, "dimension": 384})
    monkeypatch.setattr(init_cmd, "_inline_extra_installed", lambda *_args: True)
    state: dict[str, Any] = {}

    @click.command()
    def step() -> None:
        init_cmd._step_embedding(state)

    result = CliRunner().invoke(step, input=f"2\n{answer}\n")
    assert result.exit_code == 0, result.output
    assert (state["model"], state["_model_named"]) == (model, named)
    assert ("[0] Keep the configured model" in result.output) is bool(configured)
    kept = bool(configured) and not named
    assert ("downloaded automatically" in result.output) is not kept


@pytest.mark.parametrize(
    ("answers", "provider", "named"),
    [
        ("\n", "none", False),
        ("3\n\n", "ollama", False),
        ("3\n2\n", "ollama", True),
        ("4\ny\n\nkey\n", "openai", False),
        ("4\ny\n2\nkey\n", "openai", True),
    ],
)
def test_a_menu_default_names_no_model(home, monkeypatch, answers, provider, named) -> None:
    for name in ("_ollama_available", "_ollama_running"):
        monkeypatch.setattr(init_cmd, name, lambda: True)
    monkeypatch.setattr(init_cmd, "_ollama_has_model", lambda _model: True)
    monkeypatch.setattr(init_cmd, "_test_openai_key", lambda _key: True)
    state: dict[str, Any] = {}

    @click.command()
    def step() -> None:
        init_cmd._step_embedding(state)

    result = CliRunner().invoke(step, input=answers)
    assert result.exit_code == 0, result.output
    assert (state["provider"], state["_model_named"]) == (provider, named)


@pytest.mark.parametrize("content", [b'{"embedding": ', b'{"a": "caf\xe9"}'], ids=["json", "utf8"])
def test_advanced_goes_on_over_an_unreadable_config(home, content: bytes) -> None:
    (home / ".memtomem/config.json").write_bytes(content)
    assert init_cmd._saved_onnx_embedding() is None


def test_advanced_keeps_the_model_to_the_end(home) -> None:
    """Every step of the full wizard, with Enter wherever it offers a default."""
    _seed(home, "bge-m3", 1024, max_sequence_tokens=2048)
    _save(home, embedding=BGE)
    # Provider ONNX, then the reranker, the memory directory and Enter for the rest.
    answers = f"2\n\n\n{home / 'notes'}\ny\n" + "\n" * 12
    args = ["--advanced", "--mcp", "skip"]
    result = CliRunner().invoke(init_cmd.init, args, input=answers)
    assert result.exit_code == 0, result.output
    assert "Setup complete!" in result.output
    assert _saved(home)["embedding"] == BGE
    _assert_opens_unharmed()
