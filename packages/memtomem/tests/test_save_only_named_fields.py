"""A save that names its fields changes only those in config.json (#4431).

The running config can hold values of other fields that nobody asked to save.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.config import (
    Mem2MemConfig,
    UnsavedDependencyError,
    UnusableConfigFileError,
    save_config_overrides,
)
from memtomem.config_signature import _build_config
from memtomem.server.tools import status_config
from memtomem.web import hot_reload

from .helpers import write_new_revision
from .test_mcp_config_save_rollback import install_app
from .test_web_hot_reload import app as app, client as client, home as home

# Keeps the auto_discover migration, which also writes the file, out of these tests.
MIGRATED = {"auto_discover": False}
TOP_K = "search.default_top_k"
E5 = {"provider": "onnx", "model": "intfloat/multilingual-e5-small", "dimension": 384}
POOLS = {"rerank": {"min_pool": 100, "max_pool": 200}, "indexing": MIGRATED}


@pytest.fixture
def path(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name, raising=False)
    target = home / ".memtomem" / "config.json"
    (target.parent / "config.d").mkdir(parents=True, exist_ok=True)
    return target


def _write(path: Path, data: dict[str, Any]) -> None:
    write_new_revision(path, json.dumps(data))


def _disk(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load() -> Mem2MemConfig:
    return _build_config(migrate=False, quiet=True)


# ── Fields the save does not name ───────────────────────────────────────────


@pytest.mark.parametrize("variable", [None, "99"], ids=["no-variable", "variable"])
@pytest.mark.parametrize("saved", [{"rrf_k": 77}, {}], ids=["saved", "absent"])
@pytest.mark.parametrize("running", ["other", "default"])
def test_a_runtime_value_of_another_field_is_not_saved(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str | None,
    saved: dict[str, int],
    running: str,
) -> None:
    _write(path, {"search": saved, "indexing": MIGRATED})
    if variable:
        monkeypatch.setenv("MEMTOMEM_SEARCH__RRF_K", variable)
    config = _load()
    config.search.rrf_k = 88 if running == "other" else Mem2MemConfig().search.rrf_k
    config.search.default_top_k = 7
    save_config_overrides(config, changed={TOP_K})

    assert _disk(path)["search"] == {**saved, "default_top_k": 7}


def test_a_save_without_names_still_writes_every_running_value(path: Path) -> None:
    _write(path, {"search": {"rrf_k": 77}, "indexing": MIGRATED})
    config = _load()
    config.search.rrf_k = 88
    save_config_overrides(config)

    assert _disk(path)["search"] == {"rrf_k": 88}


def test_a_named_value_equal_to_the_default_is_removed(path: Path) -> None:
    _write(path, {"search": {"rrf_k": 77}, "indexing": MIGRATED})
    config = _load()
    config.search.rrf_k = Mem2MemConfig().search.rrf_k
    save_config_overrides(config, changed={"search.rrf_k"})

    assert _disk(path) == {"indexing": MIGRATED}


def test_a_value_stays_when_only_that_field_of_a_fragment_is_skipped(path: Path) -> None:
    """The named-save half of #4437."""
    default = list(Mem2MemConfig().search.rrf_weights)
    _write(path, {"search": {"rrf_weights": default}, "indexing": MIGRATED})
    write_new_revision(path.parent / "config.d" / "a.json", '{"search": {"rrf_weights": [-1, 0]}}')
    save_config_overrides(_load(), changed={"mmr.enabled"})

    assert _disk(path)["search"] == {"rrf_weights": default}


def test_an_unrelated_section_stays_as_it_is(path: Path) -> None:
    _write(path, {"mmr": {}, "indexing": MIGRATED})
    config = _load()
    config.search.default_top_k = 7
    save_config_overrides(config, changed={TOP_K})

    assert _disk(path) == {"mmr": {}, "indexing": MIGRATED, "search": {"default_top_k": 7}}


# ── memory_dirs, which the auto_discover migration writes ───────────────────


def test_the_default_directories_of_the_migration_are_removed(path: Path) -> None:
    _write(path, {})
    result = CliRunner().invoke(cli, ["config", "set", TOP_K, "7"])

    assert result.exit_code == 0, result.output
    assert _disk(path) == {"indexing": MIGRATED, "search": {"default_top_k": 7}}


@pytest.mark.parametrize("protected", [False, True])
def test_directories_another_process_saved_stay(path: Path, protected: bool) -> None:
    """The older running config still holds the default list."""
    _write(path, {"indexing": MIGRATED})
    config = _load()
    default = str(config.indexing.memory_dirs[0])
    newer = {**MIGRATED, "memory_dirs": ["~/custom"]}
    if protected:
        newer["read_only_memory_dirs"] = [default]
    _write(path, {"indexing": newer})
    config.search.default_top_k = 7
    save_config_overrides(config, changed={TOP_K})

    saved = _disk(path)
    assert saved["indexing"]["memory_dirs"] == ["~/custom"]
    assert saved["search"] == {"default_top_k": 7}


def test_directories_a_variable_hides_stay(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(path, {"indexing": {**MIGRATED, "memory_dirs": ["~/mine"]}})
    monkeypatch.setenv("MEMTOMEM_INDEXING__MEMORY_DIRS", '["~/from-env"]')
    save_config_overrides(_load(), changed={TOP_K})

    assert _disk(path)["indexing"]["memory_dirs"] == ["~/mine"]


# ── An edit that a restart would not accept ─────────────────────────────────


def test_an_edit_valid_only_beside_a_runtime_value_is_refused(path: Path) -> None:
    _write(path, POOLS)
    before = path.read_bytes()
    config = _load()
    config.rerank.min_pool, config.rerank.max_pool = 10, 50
    with pytest.raises(UnsavedDependencyError, match="was not saved.*mm config show") as refused:
        save_config_overrides(config, changed={"rerank.max_pool"})

    assert isinstance(refused.value, UnusableConfigFileError)
    assert path.read_bytes() == before

    # Both orders the message offers.
    save_config_overrides(config, changed={"rerank.min_pool"})
    save_config_overrides(config, changed={"rerank.max_pool"})
    assert _disk(path)["rerank"] == {"min_pool": 10, "max_pool": 50}
    _write(path, POOLS)
    save_config_overrides(config, changed={"rerank.min_pool", "rerank.max_pool"})
    assert _load().rerank.max_pool == 50


def test_an_edit_that_conflicts_with_a_variable_is_refused(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, {"rerank": {"max_pool": 200}, "indexing": MIGRATED})
    before = path.read_bytes()
    monkeypatch.setenv("MEMTOMEM_RERANK__MIN_POOL", "100")
    config = _load()
    config.rerank.min_pool, config.rerank.max_pool = 10, 50
    with pytest.raises(UnsavedDependencyError):
        save_config_overrides(config, changed={"rerank.max_pool"})

    assert path.read_bytes() == before


def test_an_edit_that_would_stop_the_next_start_is_refused(path: Path) -> None:
    """Another process selected E5, whose budget the running config does not know."""
    _write(path, {"indexing": MIGRATED})
    config = _load()
    _write(path, {"embedding": E5, "indexing": MIGRATED})
    before = path.read_bytes()
    _build_config(migrate=False, quiet=True, validate_profile=True)
    config.indexing.target_chunk_tokens = 400
    with pytest.raises(UnsavedDependencyError):
        save_config_overrides(config, changed={"indexing.target_chunk_tokens"})

    assert path.read_bytes() == before


def test_a_file_that_did_not_load_before_does_not_refuse_the_edit(path: Path) -> None:
    _write(path, {"indexing": MIGRATED})
    config = _load()
    _write(path, {"embedding": E5, "indexing": {**MIGRATED, "target_chunk_tokens": 400}})
    with pytest.raises(ValueError):
        _build_config(migrate=False, quiet=True, validate_profile=True)
    config.embedding.batch_size = 32
    save_config_overrides(config, changed={"embedding.batch_size"})

    assert _disk(path)["embedding"]["batch_size"] == 32


def test_a_conflict_in_another_section_does_not_refuse_the_edit(path: Path) -> None:
    broken = {"min_pool": 100, "max_pool": 10}
    _write(path, {"rerank": broken, "indexing": MIGRATED})
    config = _load()
    config.search.default_top_k = 7
    save_config_overrides(config, changed={TOP_K})

    assert _disk(path) == {
        "rerank": broken,
        "indexing": MIGRATED,
        "search": {"default_top_k": 7},
    }


# ── MCP, Web UI and CLI ─────────────────────────────────────────────────────


async def test_mcp_saves_only_the_persisted_key(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, {"search": {"rrf_k": 77}, "indexing": MIGRATED})
    app = install_app(monkeypatch, _load())
    assert "not persisted" in await status_config.mem_config("search.rrf_k", "88")
    answer = await status_config.mem_config(TOP_K, "7", persist=True)

    assert "(persisted to config.json)" in answer
    assert _disk(path)["search"] == {"rrf_k": 77, "default_top_k": 7}
    assert app.config.search.rrf_k == 88


async def test_mcp_rolls_a_refused_edit_back_without_restart_advice(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, POOLS)
    before = path.read_bytes()
    app = install_app(monkeypatch, _load())
    app.config.rerank.min_pool = 10
    answer = await status_config.mem_config("rerank.max_pool", "50", persist=True)

    assert "was not saved" in answer and "rolled back" in answer
    assert "restart the MCP server" not in answer
    assert (app.config.rerank.min_pool, app.config.rerank.max_pool) == (10, 200)
    assert path.read_bytes() == before


async def test_web_saves_only_the_patched_field(path: Path, app, client) -> None:
    _write(path, {"search": {"rrf_k": 77}, "indexing": MIGRATED})
    app.state.config = hot_reload._build_fresh_config()
    hot_reload.initialize_reload_state(app)
    response = await client.patch("/api/config", json={"search": {"rrf_k": 88}})
    assert response.status_code == 200, response.text
    response = await client.patch("/api/config?persist=true", json={"mmr": {"enabled": True}})
    assert response.status_code == 200, response.text

    assert _disk(path) == {
        "search": {"rrf_k": 77},
        "indexing": MIGRATED,
        "mmr": {"enabled": True},
    }


async def test_web_answers_409_to_a_refused_edit(
    path: Path, app, client, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, POOLS)
    before = path.read_bytes()
    app.state.config = hot_reload._build_fresh_config()
    hot_reload.initialize_reload_state(app)
    monkeypatch.setattr("memtomem.web.routes.system.create_reranker", lambda _: None)
    monkeypatch.setattr("memtomem.web.routes.system._validate_reranker_ready", AsyncMock())
    response = await client.patch("/api/config", json={"rerank": {"min_pool": 10}})
    assert response.status_code == 200, response.text
    response = await client.patch("/api/config?persist=true", json={"rerank": {"max_pool": 50}})

    assert response.status_code == 409, response.text
    assert "was not saved" in response.json()["detail"]
    assert app.state.config.rerank.max_pool == 200
    assert path.read_bytes() == before


def test_cli_names_the_reason_and_saves_nothing(path: Path) -> None:
    """The legacy ``top_k`` takes over once the default ``min_pool`` is not stored (#4452)."""
    rerank = {"top_k": 100, "min_pool": 10, "max_pool": 50}
    _write(path, {"rerank": rerank, "indexing": MIGRATED})
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["config", "set", "rerank.min_pool", "20"])

    assert result.exit_code == 1, result.output
    assert "was not saved" in result.output
    reason = "with it: rerank.max_pool (50) must be >= rerank.min_pool (100)"
    assert reason in " ".join(result.output.split())
    assert path.read_bytes() == before
