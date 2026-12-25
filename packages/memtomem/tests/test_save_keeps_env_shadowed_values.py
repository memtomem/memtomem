"""A save keeps config.json values that an environment variable hides (#4415)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem import config as _cfg
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig, load_config_overrides, save_config_overrides
from memtomem.errors import ConfigError
from memtomem.web import hot_reload

from .helpers import set_home
from .test_web_hot_reload import _write_config, app as app, client as client, home as home

# Keeps the auto_discover migration, which also writes the file, out of these tests.
MIGRATED = {"auto_discover": False}

SHADOWED = [
    pytest.param(
        "MEMTOMEM_INDEXING__MEMORY_DIRS",
        '["/from-env"]',
        {"indexing": {"memory_dirs": ["/vault"], **MIGRATED}},
        "indexing.memory_dirs",
        [Path("/vault")],
        [Path("/from-env")],
        id="memory_dirs",
    ),
    pytest.param(
        "MEMTOMEM_SEARCH__RRF_K",
        "99",
        {"search": {"rrf_k": 77}, "indexing": MIGRATED},
        "search.rrf_k",
        77,
        99,
        id="scalar",
    ),
    pytest.param(
        "MEMTOMEM_MMR__ENABLED",
        "true",
        {"mmr": {"enabled": False, "lambda_param": 0.3}, "indexing": MIGRATED},
        "mmr.enabled",
        False,
        True,
        id="saved-value-equals-the-default",
    ),
    pytest.param(
        "MEMTOMEM_MMR",
        '{"enabled": true}',
        {"mmr": {"enabled": False, "lambda_param": 0.3}, "indexing": MIGRATED},
        "mmr.enabled",
        False,
        True,
        id="whole-section-variable",
    ),
    pytest.param(
        "MEMTOMEM_SEARCH__RRF_K",
        "99",
        {"search": {"rrf_k": 99}, "indexing": MIGRATED},
        "search.rrf_k",
        99,
        99,
        id="saved-value-equals-the-variable",
    ),
]


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated HOME, config.json and config.d, with no ambient ``MEMTOMEM_*``."""
    import os

    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name, raising=False)
    set_home(monkeypatch, tmp_path)
    target = tmp_path / "config.json"
    monkeypatch.setattr(_cfg, "_override_path", lambda: target)
    monkeypatch.setattr(_cfg, "_config_d_path", lambda: tmp_path / "config.d")
    return target


def _load() -> Mem2MemConfig:
    config = Mem2MemConfig()
    load_config_overrides(config, migrate=False)
    return config


def _value(config: Mem2MemConfig, key: str) -> object:
    section, field = key.split(".")
    value = getattr(getattr(config, section), field)
    return [Path(p) for p in value] if isinstance(value, list) else value


def _disk(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("changed", [None, {"search.default_top_k"}], ids=["unnamed", "named"])
@pytest.mark.parametrize(
    ("variable", "value", "saved", "key", "from_file", "from_variable"), SHADOWED
)
def test_an_unrelated_save_keeps_the_hidden_value(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    value: str,
    saved: dict,
    key: str,
    from_file: object,
    from_variable: object,
    changed: set[str] | None,
) -> None:
    path.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setenv(variable, value)
    config = _load()
    assert _value(config, key) == from_variable
    config.search.default_top_k = 44
    save_config_overrides(config, changed=changed)

    assert _disk(path) == {
        **saved,
        "search": {**saved.get("search", {}), "default_top_k": 44},
    }
    monkeypatch.delenv(variable)
    assert _value(_load(), key) == from_file


def test_a_hidden_path_under_home_still_names_the_same_directory(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every save respells paths under HOME as ``~/...``; the directory must not change."""
    vault = Path.home() / "vault"
    path.write_text(
        json.dumps({"indexing": {"memory_dirs": [str(vault)], **MIGRATED}}), encoding="utf-8"
    )
    monkeypatch.setenv("MEMTOMEM_INDEXING__MEMORY_DIRS", '["/from-env"]')
    config = _load()
    config.search.default_top_k = 44
    save_config_overrides(config, changed={"search.default_top_k"})

    monkeypatch.delenv("MEMTOMEM_INDEXING__MEMORY_DIRS")
    assert [Path(p).expanduser() for p in _load().indexing.memory_dirs] == [vault]


def test_a_named_edit_to_the_variables_value_still_removes_the_entry(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_text(json.dumps({"search": {"rrf_k": 77}, "indexing": MIGRATED}), encoding="utf-8")
    monkeypatch.setenv("MEMTOMEM_SEARCH__RRF_K", "99")

    receipt = save_config_overrides(_load(), changed={"search.rrf_k"})

    assert receipt.pruned("search", "rrf_k")
    assert _disk(path) == {"indexing": MIGRATED}


@pytest.mark.parametrize("named", [False, True])
def test_only_an_unnamed_save_removes_a_redundant_neighbour(
    path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """The variable protects only the field it sets; a named save changes only its field."""
    default = Mem2MemConfig().search.bm25_candidates
    path.write_text(
        json.dumps({"search": {"rrf_k": 77, "bm25_candidates": default}, "indexing": MIGRATED}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMTOMEM_SEARCH__RRF_K", "99")
    config = _load()
    config.search.default_top_k = 44
    save_config_overrides(config, changed={"search.default_top_k"} if named else None)

    kept = {"bm25_candidates": default} if named else {}
    assert _disk(path)["search"] == {"rrf_k": 77, "default_top_k": 44, **kept}


def test_a_hidden_value_can_conflict_with_a_later_edit(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Known limit: an edit is checked against the values in effect, not the hidden ones."""
    path.write_text(
        json.dumps({"rerank": {"min_pool": 100, "max_pool": 200}, "indexing": MIGRATED}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MEMTOMEM_RERANK__MIN_POOL", "20")
    result = CliRunner().invoke(cli, ["config", "set", "rerank.max_pool", "50"])
    assert result.exit_code == 0, result.output
    assert _disk(path)["rerank"] == {"min_pool": 100, "max_pool": 50}

    monkeypatch.delenv("MEMTOMEM_RERANK__MIN_POOL")
    (diagnostic,) = _load().load_diagnostics
    assert diagnostic.section == "rerank"
    assert "rerank.max_pool (50) must be >= rerank.min_pool (100)" in diagnostic.error


def test_unset_repairs_a_conflict_that_stops_the_load(
    path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With read-only roots the same conflict is an error, and ``set`` cannot load to fix it."""
    indexing = {
        "read_only_memory_dirs": [str(tmp_path / "ro")],
        "target_chunk_tokens": 500,
        **MIGRATED,
    }
    path.write_text(json.dumps({"indexing": indexing}), encoding="utf-8")
    monkeypatch.setenv("MEMTOMEM_INDEXING__TARGET_CHUNK_TOKENS", "300")
    result = CliRunner().invoke(cli, ["config", "set", "indexing.max_chunk_tokens", "400"])
    assert result.exit_code == 0, result.output

    monkeypatch.delenv("MEMTOMEM_INDEXING__TARGET_CHUNK_TOKENS")
    with pytest.raises(ConfigError, match="target_chunk_tokens"):
        _load()

    result = CliRunner().invoke(cli, ["config", "unset", "indexing.target_chunk_tokens"])
    assert result.exit_code == 0, result.output
    assert _load().indexing.max_chunk_tokens == 400


@pytest.mark.parametrize("operation", ["patch", "save"])
async def test_the_web_routes_keep_a_hidden_value(
    operation: str, home, app, client, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = {"rerank": {"oversample": 3.5}, "indexing": MIGRATED}
    path = _write_config(home, saved)
    monkeypatch.setenv("MEMTOMEM_RERANK__OVERSAMPLE", "4.5")
    app.state.config = hot_reload._build_fresh_config()
    app.state.config_signature = hot_reload.current_signature()
    assert app.state.config.rerank.oversample == 4.5

    if operation == "patch":
        monkeypatch.setattr("memtomem.web.routes.system.create_reranker", lambda _: None)
        monkeypatch.setattr("memtomem.web.routes.system._validate_reranker_ready", AsyncMock())
        response = await client.patch(
            "/api/config?persist=true", json={"rerank": {"max_pool": 150}}
        )
        saved["rerank"]["max_pool"] = 150
    else:
        response = await client.post("/api/config/save")

    assert response.status_code == 200, response.text
    assert _disk(path) == saved
