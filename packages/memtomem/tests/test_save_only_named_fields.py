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


@pytest.mark.parametrize("named", [True, False])
def test_a_value_beside_a_skipped_fragment_field_stays_only_in_a_named_save(
    path: Path, named: bool
) -> None:
    """An unnamed save still removes it (#4437)."""
    default = list(Mem2MemConfig().search.rrf_weights)
    _write(path, {"search": {"rrf_weights": default}, "indexing": MIGRATED})
    fragment = {"search": {"rrf_weights": [-1, 0], "rrf_k": 81}}
    write_new_revision(path.parent / "config.d" / "a.json", json.dumps(fragment))
    config = _load()
    assert config.search.rrf_k == 81  # only the one field is skipped
    assert config.load_diagnostics == ()
    save_config_overrides(config, changed={"mmr.enabled"} if named else None)

    assert _disk(path).get("search") == ({"rrf_weights": default} if named else None)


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

    # What the guide offers: the other value first, or both at once.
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


@pytest.mark.parametrize(
    ("indexing", "edit"),
    [
        ({"target_chunk_tokens": 400}, {"embedding.batch_size": 32}),
        # The edit would add a second fault, which `mm config set` cannot repair.
        (
            {"target_chunk_tokens": 400, "read_only_memory_dirs": ["~/vault"]},
            {"indexing.max_chunk_tokens": 350},
        ),
        # A fault in another edited section must not pass behind the first one.
        (
            {"target_chunk_tokens": 400},
            {"embedding.batch_size": 32, "rerank.max_pool": 50},
        ),
    ],
    ids=["unrelated-field", "second-fault", "two-sections"],
)
def test_a_file_that_did_not_load_before_refuses_the_edit(
    path: Path, indexing: dict[str, Any], edit: dict[str, int]
) -> None:
    """The running config is older than the file."""
    _write(path, {"embedding": E5, "indexing": MIGRATED})
    config = _load()
    _write(path, {**POOLS, "embedding": E5, "indexing": {**MIGRATED, **indexing}})
    before = path.read_bytes()
    with pytest.raises(ValueError):
        _build_config(migrate=False, quiet=True, validate_profile=True)
    config.rerank.min_pool = 10
    for name, value in edit.items():
        section, key = name.split(".")
        setattr(getattr(config, section), key, value)
    with pytest.raises(UnsavedDependencyError):
        save_config_overrides(config, changed=set(edit))

    assert path.read_bytes() == before


def test_a_refusal_blames_no_section(path: Path) -> None:
    """``embedding`` is ignored, so the indexing edit is checked too, but it is valid."""
    _write(path, {**POOLS, "embedding": {**E5, "dimension": 999}})
    config = _load()
    config.indexing.max_chunk_tokens = 600
    config.rerank.min_pool, config.rerank.max_pool = 10, 50
    with pytest.raises(UnsavedDependencyError) as refused:
        save_config_overrides(config, changed={"indexing.max_chunk_tokens", "rerank.max_pool"})

    assert "[" not in str(refused.value)


def test_a_refusal_does_not_log_that_the_file_is_wrong(
    path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _write(path, POOLS)
    config = _load()
    config.rerank.min_pool, config.rerank.max_pool = 10, 50
    caplog.clear()
    with pytest.raises(UnsavedDependencyError):
        save_config_overrides(config, changed={"rerank.max_pool"})

    assert caplog.records == []


def test_a_fault_that_stops_the_start_does_not_refuse_another_section(path: Path) -> None:
    """The edit neither causes nor repairs it, and the other section stays as it is."""
    _write(path, {"embedding": E5, "indexing": MIGRATED})
    config = _load()
    broken = {"embedding": E5, "indexing": {**MIGRATED, "target_chunk_tokens": 400}}
    _write(path, broken)
    config.search.default_top_k = 7
    save_config_overrides(config, changed={TOP_K})

    assert _disk(path) == {**broken, "search": {"default_top_k": 7}}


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


def test_cli_names_the_reason_and_saves_nothing(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another process pins a higher ``min_pool`` before the CLI saves ``max_pool``."""
    _write(path, {"indexing": MIGRATED})
    real_save = save_config_overrides
    before: bytes | None = None

    def _race_then_save(*args: Any, **kwargs: Any):
        nonlocal before
        _write(path, POOLS)
        before = path.read_bytes()
        return real_save(*args, **kwargs)

    monkeypatch.setattr("memtomem.config.save_config_overrides", _race_then_save)
    result = CliRunner().invoke(cli, ["config", "set", "rerank.max_pool", "50"])

    assert result.exit_code == 1, result.output
    assert "was not saved" in result.output
    reason = "with it: rerank.max_pool (50) must be >= rerank.min_pool (100)"
    assert reason in " ".join(result.output.split())
    assert before is not None and path.read_bytes() == before


# ── Legacy rerank.top_k (#4452) ─────────────────────────────────────────────


@pytest.mark.parametrize("max_pool", [200, 50])
def test_setting_min_pool_to_default_retires_legacy_top_k_cli(path: Path, max_pool: int) -> None:
    """``mm config set rerank.min_pool 20`` takes effect even with ``rerank.top_k`` (#4452)."""
    rerank = {"top_k": 100, "min_pool": 10, "max_pool": max_pool}
    _write(path, {"rerank": rerank, "indexing": MIGRATED})

    result = CliRunner().invoke(cli, ["config", "set", "rerank.min_pool", "20"])

    assert result.exit_code == 0, result.output
    assert _disk(path)["rerank"] == {"max_pool": max_pool}
    loaded = _load()
    assert loaded.rerank.min_pool == 20
    assert loaded.rerank.max_pool == max_pool


def test_setting_min_pool_to_default_when_only_top_k_was_saved(path: Path) -> None:
    _write(path, {"rerank": {"top_k": 100}, "indexing": MIGRATED})

    result = CliRunner().invoke(cli, ["config", "set", "rerank.min_pool", "20"])

    assert result.exit_code == 0, result.output
    assert _disk(path) == {"indexing": MIGRATED}
    assert _load().rerank.min_pool == 20


def test_unnamed_save_retires_top_k_when_min_pool_resets_to_default(path: Path) -> None:
    _write(path, {"rerank": {"top_k": 100, "min_pool": 10, "max_pool": 50}, "indexing": MIGRATED})
    config = _load()
    config.rerank.min_pool = Mem2MemConfig().rerank.min_pool
    save_config_overrides(config)

    assert _disk(path)["rerank"] == {"max_pool": 50}
    loaded = _load()
    assert (loaded.rerank.min_pool, loaded.rerank.max_pool) == (20, 50)


async def test_web_patch_retires_legacy_top_k_when_min_pool_resets_to_default(
    path: Path, app, client
) -> None:
    _write(path, {"rerank": {"top_k": 100, "min_pool": 10, "max_pool": 50}, "indexing": MIGRATED})
    app.state.config = hot_reload._build_fresh_config()
    hot_reload.initialize_reload_state(app)

    response = await client.patch("/api/config?persist=true", json={"rerank": {"min_pool": 20}})

    assert response.status_code == 200, response.text
    assert _disk(path)["rerank"] == {"max_pool": 50}
    loaded = _load()
    assert (loaded.rerank.min_pool, loaded.rerank.max_pool) == (20, 50)


async def test_mcp_config_retires_legacy_top_k_when_min_pool_resets_to_default(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, {"rerank": {"top_k": 100, "min_pool": 10, "max_pool": 50}, "indexing": MIGRATED})
    app = install_app(monkeypatch, _load())

    answer = await status_config.mem_config("rerank.min_pool", "20", persist=True)

    assert "Error" not in answer, answer
    assert _disk(path)["rerank"] == {"max_pool": 50}
    loaded = _load()
    assert (loaded.rerank.min_pool, loaded.rerank.max_pool) == (20, 50)
    assert app.config.rerank.min_pool == 20


def test_setting_min_pool_to_fragment_value_retires_legacy_top_k(path: Path) -> None:
    _write(path, {"rerank": {"top_k": 100, "min_pool": 10}, "indexing": MIGRATED})
    write_new_revision(
        path.parent / "config.d" / "a.json", json.dumps({"rerank": {"min_pool": 40}})
    )

    result = CliRunner().invoke(cli, ["config", "set", "rerank.min_pool", "40"])

    assert result.exit_code == 0, result.output
    assert _disk(path) == {"indexing": MIGRATED}
    assert _load().rerank.min_pool == 40


def test_unrelated_save_leaves_legacy_top_k_alone(path: Path) -> None:
    _write(path, {"rerank": {"top_k": 100, "max_pool": 200}, "indexing": MIGRATED})
    config = _load()
    config.rerank.enabled = True
    save_config_overrides(config, changed={"rerank.enabled"})

    assert _disk(path)["rerank"] == {"top_k": 100, "max_pool": 200, "enabled": True}
    assert _load().rerank.min_pool == 100


def test_unnamed_save_keeps_legacy_top_k_hidden_by_env_var(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(path, {"rerank": {"top_k": 100}, "indexing": MIGRATED})
    monkeypatch.setenv("MEMTOMEM_RERANK__MIN_POOL", "50")
    config = _load()
    save_config_overrides(config)

    assert _disk(path)["rerank"] == {"top_k": 100}


@pytest.mark.parametrize(
    ("name", "value"),
    [("MEMTOMEM_RERANK__TOP_K", "50"), ("MEMTOMEM_RERANK", '{"top_k": 50}')],
    ids=["field", "section"],
)
def test_unnamed_save_keeps_legacy_top_k_hidden_by_its_own_variable(
    path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """The variable can carry the old name too; the saved value applies again without it."""
    _write(path, {"rerank": {"top_k": 100}, "indexing": MIGRATED})
    monkeypatch.setenv(name, value)
    config = _load()
    assert config.rerank.min_pool == 50
    save_config_overrides(config)

    assert _disk(path)["rerank"] == {"top_k": 100}
    monkeypatch.delenv(name)
    assert _load().rerank.min_pool == 100


def test_unnamed_save_prunes_min_pool_edited_to_the_value_of_a_top_k_variable(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The variable does not hide a saved ``min_pool``, so this match is an edit."""
    _write(path, {"rerank": {"min_pool": 30}, "indexing": MIGRATED})
    monkeypatch.setenv("MEMTOMEM_RERANK__TOP_K", "50")
    config = _load()
    assert config.rerank.min_pool == 30
    config.rerank.min_pool = 50
    save_config_overrides(config)

    assert _disk(path) == {"indexing": MIGRATED}
    assert _load().rerank.min_pool == 50


@pytest.mark.parametrize("named", [True, False])
def test_saving_another_min_pool_retires_legacy_top_k(path: Path, named: bool) -> None:
    _write(path, {"rerank": {"top_k": 100}, "indexing": MIGRATED})
    config = _load()
    config.rerank.min_pool = 30
    save_config_overrides(config, changed={"rerank.min_pool"} if named else None)

    assert _disk(path)["rerank"] == {"min_pool": 30}
    assert _load().rerank.min_pool == 30


def test_unnamed_save_keeps_legacy_top_k_while_a_fragment_is_ignored(path: Path) -> None:
    """The fragment can set another value once it is fixed, so 20 is not redundant."""
    fragment = path.parent / "config.d" / "a.json"
    write_new_revision(fragment, json.dumps({"rerank": {"min_pool": 40, "max_pool": 10}}))
    _write(path, {"rerank": {"top_k": 20}, "indexing": MIGRATED})
    save_config_overrides(_build_config(migrate=False, quiet=True, strict_overrides=False))

    assert _disk(path)["rerank"] == {"top_k": 20}
