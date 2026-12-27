"""A config load that is given its environment in place of ``os.environ`` (#4430).

Measured on pydantic-settings 2.7.0 and 2.16.4: ``Mem2MemConfig.from_environment``
with a copy of ``os.environ`` builds what ``Mem2MemConfig()`` builds.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from memtomem.config import (
    Mem2MemConfig,
    env_bindings_for,
    env_var_owning,
    load_config_overrides,
)
from memtomem.config_signature import _build_config

_ENVIRONMENTS = {
    "none": {},
    "field": {"MEMTOMEM_INDEXING__READ_ONLY_MEMORY_DIRS": '["/vault"]'},
    "lower-case": {
        "memtomem_indexing__memory_dirs": '["/m"]',
        "memtomem_search__default_top_k": "7",
    },
    "section": {"MEMTOMEM_INDEXING": '{"max_chunk_tokens": 700, "MEMORY_DIRS": ["/m"]}'},
    "section-and-field": {
        "MEMTOMEM_INDEXING": '{"max_chunk_tokens": 700, "memory_dirs": ["/a"]}',
        "MEMTOMEM_INDEXING__MEMORY_DIRS": '["/b"]',
    },
    "embedding": {
        "MEMTOMEM_EMBEDDING__PROVIDER": "onnx",
        "MEMTOMEM_EMBEDDING__MODEL": "multilingual-e5-small",
        "MEMTOMEM_EMBEDDING__DIMENSION": "384",
    },
    "embedding-other-model": {
        "MEMTOMEM_EMBEDDING__PROVIDER": "onnx",
        "MEMTOMEM_EMBEDDING__MODEL": "bge-m3",
        "MEMTOMEM_EMBEDDING__DIMENSION": "1024",
    },
}


def _view(cfg: Mem2MemConfig) -> tuple[dict, dict, tuple]:
    fields_set = {
        name: sorted(getattr(cfg, name).model_fields_set) for name in type(cfg).model_fields
    }
    return cfg.model_dump(), fields_set, cfg.load_diagnostics


def _set(monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]) -> None:
    for name in [name for name in os.environ if name.lower().startswith("memtomem_")]:
        monkeypatch.delenv(name)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".memtomem" / "config.d").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _set(monkeypatch, {})
    return home


def _write_files(home: Path, tmp_path: Path) -> dict[str, list[str]]:
    """A fragment and a config.json that each set the lists a variable can hold back."""
    paths = {name: [str(tmp_path / name)] for name in ("fragment", "file", "vault")}
    state = home / ".memtomem"
    fragment = {"indexing": {"memory_dirs": paths["fragment"], "max_chunk_tokens": 600}}
    (state / "config.d" / "0.json").write_text(json.dumps(fragment), encoding="utf-8")
    override = {
        "indexing": {"memory_dirs": paths["file"], "read_only_memory_dirs": paths["vault"]},
        "search": {"default_top_k": 3},
    }
    (state / "config.json").write_text(json.dumps(override), encoding="utf-8")
    return paths


@pytest.mark.parametrize("environment", _ENVIRONMENTS.values(), ids=_ENVIRONMENTS.keys())
def test_a_copy_of_the_process_environment_builds_the_same_config(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    _set(monkeypatch, environment)

    assert _view(Mem2MemConfig.from_environment(dict(os.environ))) == _view(Mem2MemConfig())


def test_an_invalid_variable_is_refused_from_a_mapping_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(monkeypatch, {"MEMTOMEM_SEARCH__DEFAULT_TOP_K": "0"})

    with pytest.raises(ValueError, match="default_top_k must be positive"):
        Mem2MemConfig()
    given = dict(os.environ)
    _set(monkeypatch, {})
    with pytest.raises(ValueError, match="default_top_k must be positive"):
        Mem2MemConfig.from_environment(given)


def test_only_the_given_mapping_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, {"MEMTOMEM_SEARCH__DEFAULT_TOP_K": "7"})
    before = dict(os.environ)

    assert Mem2MemConfig.from_environment({}).search.default_top_k != 7
    given = Mem2MemConfig.from_environment({"memtomem_search__default_top_k": "9"})
    assert given.search.default_top_k == 9
    assert dict(os.environ) == before


@pytest.mark.parametrize("environment", _ENVIRONMENTS.values(), ids=_ENVIRONMENTS.keys())
def test_a_load_given_a_copy_of_the_process_environment_is_the_same_load(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    _write_files(home, tmp_path)
    _set(monkeypatch, environment)

    assert _view(_build_config(quiet=True, _environ=dict(os.environ))) == _view(
        _build_config(quiet=True)
    )


@pytest.mark.parametrize(
    "environment",
    [
        {"MEMTOMEM_INDEXING__MEMORY_DIRS": '["/held"]'},
        {"MEMTOMEM_INDEXING": '{"memory_dirs": ["/held"], "max_chunk_tokens": 700}'},
    ],
    ids=["field", "section"],
)
def test_a_load_given_an_environment_ignores_the_process_variables(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    """Neither the starting values nor what the files may set come from ``os.environ``."""
    paths = _write_files(home, tmp_path)
    _set(monkeypatch, environment)
    before = dict(os.environ)

    held = _build_config(quiet=True)
    assert held.indexing.memory_dirs == [Path("/held")]

    free = _build_config(quiet=True, _environ={})
    assert [str(path) for path in free.indexing.memory_dirs] == paths["file"]
    assert free.indexing.max_chunk_tokens == 600
    assert free.search.default_top_k == 3
    assert dict(os.environ) == before

    # And the other way round: the mapping holds back what the process leaves free.
    _set(monkeypatch, {})
    assert _build_config(quiet=True, _environ=environment).indexing.memory_dirs == [Path("/held")]


@pytest.mark.parametrize("environment", _ENVIRONMENTS.values(), ids=_ENVIRONMENTS.keys())
def test_a_load_given_an_empty_environment_is_a_load_in_an_empty_environment(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]
) -> None:
    _write_files(home, tmp_path)
    state = home / ".memtomem"
    override = json.loads((state / "config.json").read_text(encoding="utf-8"))
    # The fragment's setting is valid for the model that config.json names, which
    # is read after it: the load has to see that the file's model is in effect.
    override["embedding"] = {
        "provider": "onnx",
        "model": "multilingual-e5-small",
        "dimension": 384,
    }
    fragment = {"indexing": {"enrich_chunk_context": True}}
    (state / "config.d" / "1.json").write_text(json.dumps(fragment), encoding="utf-8")
    (state / "config.json").write_text(json.dumps(override), encoding="utf-8")
    expected = _view(_build_config(quiet=True))
    assert expected[0]["indexing"]["enrich_chunk_context"] is True

    _set(monkeypatch, environment)

    assert _view(_build_config(quiet=True, _environ={})) == expected


def test_ownership_is_answered_from_the_given_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, {"MEMTOMEM_INDEXING__MEMORY_DIRS": "[]"})

    assert env_var_owning("indexing", "memory_dirs") == "MEMTOMEM_INDEXING__MEMORY_DIRS"
    assert env_var_owning("indexing", "memory_dirs", environ={}) is None
    section = {"Memtomem_Indexing": '{"MEMORY_DIRS": []}'}
    (binding,) = env_bindings_for("indexing", "memory_dirs", environ=section)
    assert (binding.name, binding.whole_section) == ("Memtomem_Indexing", True)
    assert env_var_owning("indexing", "exclude_patterns", environ=section) is None


def test_a_load_given_an_environment_does_not_migrate(home: Path, tmp_path: Path) -> None:
    """The migration writes config.json, judging ownership from the process environment."""
    _write_files(home, tmp_path)
    with pytest.raises(ValueError, match="cannot migrate"):
        _build_config(migrate=True, _environ={})
    with pytest.raises(ValueError, match="cannot migrate"):
        load_config_overrides(Mem2MemConfig.from_environment({}), _environ={})
    load_config_overrides(Mem2MemConfig.from_environment({}), migrate=False, _environ={})
