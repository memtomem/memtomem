"""A save keeps config.json values while a config.d fragment is ignored (#4386).

The comparison baseline then lacks what the fragment would set, so an entry that
equals the default looks redundant although it overrides the fixed fragment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.config import (
    Mem2MemConfig,
    UnsavedDependencyError,
    assign_section_fields,
    save_config_overrides,
)
from memtomem.config_signature import _build_config
from memtomem.web import hot_reload

from .helpers import write_new_revision
from .test_web_hot_reload import app as app, client as client, home as home

# Keeps the auto_discover migration, which also writes the file, out of these tests.
MIGRATED = {"auto_discover": False}
PIN = {"rerank": {"enabled": False}, "indexing": MIGRATED}
FIXED = {"rerank": {"enabled": True, "min_pool": 20, "max_pool": 44}}
REJECTED = {"rerank": {"enabled": True, "min_pool": 99, "max_pool": 44}}
TOP_K = "search.default_top_k"
E5 = {"provider": "onnx", "model": "multilingual-e5-small", "dimension": 384}

IGNORED = [
    pytest.param(json.dumps(REJECTED), id="section-fails-validation"),
    pytest.param('{"rerank": []}', id="section-not-an-object"),
    pytest.param('{"rerank": ', id="file-not-json"),
    pytest.param("[]", id="file-not-an-object"),
]
CHANGED = pytest.mark.parametrize("changed", [None, {TOP_K}], ids=["unnamed", "named"])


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


def _fragment(path: Path, content: str | dict[str, Any]) -> None:
    text = content if isinstance(content, str) else json.dumps(content)
    write_new_revision(path.parent / "config.d" / "a.json", text)


def _disk(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load() -> Mem2MemConfig:
    return _build_config(migrate=False, quiet=True)


def _save_top_k(changed: set[str] | None = None) -> None:
    config = _load()
    config.search.default_top_k = 7
    save_config_overrides(config, changed=changed)


@CHANGED
@pytest.mark.parametrize("ignored", IGNORED)
def test_the_entry_survives_and_wins_over_the_fixed_fragment(
    path: Path, ignored: str, changed: set[str] | None
) -> None:
    _write(path, PIN)
    _fragment(path, ignored)
    _save_top_k(changed)

    assert _disk(path) == {**PIN, "search": {"default_top_k": 7}}
    _fragment(path, FIXED)
    config = _load()
    assert config.rerank.max_pool == 44  # the fragment is in use
    assert config.rerank.enabled is False


@CHANGED
@pytest.mark.parametrize(
    ("fragment", "kept"),
    [
        pytest.param(FIXED, True, id="valid-fragment"),
        pytest.param({}, False, id="nothing-sets-it"),
        pytest.param({**FIXED, "mmr": []}, True, id="other-section-ignored"),
        pytest.param({"mmr": []}, False, id="other-section-ignored-and-redundant"),
        pytest.param({"embedding": []}, False, id="embedding-covers-only-indexing"),
    ],
)
def test_a_section_with_no_ignored_content_is_compared_as_before(
    path: Path, fragment: dict[str, Any], kept: bool, changed: set[str] | None
) -> None:
    _write(path, PIN)
    _fragment(path, fragment)
    _save_top_k(changed)

    # A save that names its field leaves the others alone (#4431).
    assert ("rerank" in _disk(path)) is (kept or changed is not None)


def test_an_edit_of_another_key_in_the_section_keeps_the_entry(path: Path) -> None:
    _write(path, PIN)
    _fragment(path, REJECTED)
    result = CliRunner().invoke(cli, ["config", "set", "rerank.max_pool", "250"])

    assert result.exit_code == 0, result.output
    assert _disk(path)["rerank"] == {"enabled": False, "max_pool": 250}


@CHANGED
def test_an_ignored_embedding_section_keeps_indexing_entries(
    path: Path, changed: set[str] | None
) -> None:
    """The indexing defaults follow the profile the fragment would select."""
    _write(path, {"indexing": {"max_chunk_tokens": 512, **MIGRATED}})
    _fragment(path, {"embedding": {**E5, "dimension": 999}})
    _save_top_k(changed)

    assert _disk(path)["indexing"] == {"max_chunk_tokens": 512, **MIGRATED}
    _fragment(path, {"embedding": E5})
    assert _load().indexing.max_chunk_tokens == 512


def test_a_save_of_the_field_removes_the_entry(path: Path) -> None:
    _write(path, PIN)
    _fragment(path, REJECTED)
    result = CliRunner().invoke(cli, ["config", "set", "rerank.enabled", "false"])

    assert result.exit_code == 0, result.output
    assert _disk(path) == {"indexing": MIGRATED}


@pytest.mark.parametrize("named", [False, True])
def test_with_a_variable_too_only_a_save_of_the_field_removes_the_entry(
    path: Path, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    _write(path, PIN)
    _fragment(path, REJECTED)
    monkeypatch.setenv("MEMTOMEM_RERANK__ENABLED", "false")
    save_config_overrides(_load(), changed={"rerank.enabled" if named else TOP_K})

    assert ("rerank" in _disk(path)) is not named


@CHANGED
def test_an_absent_entry_is_not_added(path: Path, changed: set[str] | None) -> None:
    _write(path, {"indexing": MIGRATED})
    _fragment(path, REJECTED)
    _save_top_k(changed)

    assert _disk(path) == {"indexing": MIGRATED, "search": {"default_top_k": 7}}


def test_the_first_unnamed_save_after_the_fix_removes_a_redundant_entry(path: Path) -> None:
    _write(path, PIN)
    _fragment(path, REJECTED)
    _save_top_k()
    assert "rerank" in _disk(path)

    _fragment(path, {"rerank": {"max_pool": 250}})
    _save_top_k()
    assert "rerank" not in _disk(path)


@pytest.mark.parametrize(
    ("at_load", "at_save", "kept"),
    [
        pytest.param({}, REJECTED, True, id="breaks-after-the-load"),
        pytest.param(REJECTED, {}, False, id="fixed-after-the-load"),
    ],
)
def test_the_fragment_as_an_unnamed_save_reads_it_decides(
    path: Path, at_load: dict[str, Any], at_save: dict[str, Any], kept: bool
) -> None:
    """Not the one the running config was loaded with."""
    _write(path, PIN)
    _fragment(path, at_load)
    config = _load()
    config.search.default_top_k = 7
    _fragment(path, at_save)
    save_config_overrides(config)

    assert ("rerank" in _disk(path)) is kept


@pytest.mark.parametrize(
    ("at_load", "at_save", "written"),
    [
        pytest.param({}, {"search": {"default_top_k": 7}}, False, id="set-after-the-load"),
        pytest.param({"search": {"default_top_k": 7}}, {}, True, id="removed-after-the-load"),
    ],
)
def test_the_fragment_as_a_named_save_reads_it_decides(
    path: Path, at_load: dict[str, Any], at_save: dict[str, Any], written: bool
) -> None:
    """A named save leaves ``rerank`` alone (#4431), so its own field shows it."""
    _write(path, PIN)
    _fragment(path, at_load)
    config = _load()
    config.search.default_top_k = 7
    _fragment(path, at_save)
    save_config_overrides(config, changed={TOP_K})

    assert ("search" in _disk(path)) is written
    assert "rerank" in _disk(path)


def test_a_runtime_edit_is_not_combined_with_the_value_it_replaced(path: Path) -> None:
    """400 with the target of 500 would be a section the next load rejects."""
    _write(path, {"indexing": {"max_chunk_tokens": 400, **MIGRATED}})
    _fragment(path, {"indexing": None})
    config = _load()
    assign_section_fields(config.indexing, {"max_chunk_tokens": 512})
    assign_section_fields(config.indexing, {"target_chunk_tokens": 500})
    before = path.read_bytes()
    with pytest.raises(UnsavedDependencyError):
        save_config_overrides(config, changed={"indexing.target_chunk_tokens"})
    assert path.read_bytes() == before

    save_config_overrides(
        config, changed={"indexing.max_chunk_tokens", "indexing.target_chunk_tokens"}
    )
    loaded = _load()
    assert [d for d in loaded.load_diagnostics if d.layer != "config.d"] == []
    assert loaded.indexing.target_chunk_tokens == 500


@pytest.mark.parametrize(
    "fragment",
    [
        pytest.param({"indexing": {"memory_dirs": ["/a"], "max_chunk_tokens": 1}}, id="indexing"),
        pytest.param({"embedding": None, "indexing": {"memory_dirs": ["/a"]}}, id="embedding"),
    ],
)
def test_directories_the_migration_writes_do_not_stay(path: Path, fragment: dict[str, Any]) -> None:
    _write(path, {})
    _fragment(path, fragment)
    result = CliRunner().invoke(cli, ["config", "set", TOP_K, "7"])

    assert result.exit_code == 0, result.output
    assert "memory_dirs" not in _disk(path).get("indexing", {})


def test_a_kept_entry_can_conflict_with_the_fixed_fragment(path: Path) -> None:
    """Known limit; ``mm config unset`` recovers."""
    default = Mem2MemConfig().rerank.max_pool
    _write(path, {"rerank": {"max_pool": default}, "indexing": MIGRATED})
    _fragment(path, REJECTED)
    _save_top_k({TOP_K})
    _fragment(path, {"rerank": {"min_pool": default + 50, "max_pool": default + 100}})

    (diagnostic,) = _load().load_diagnostics
    assert (diagnostic.layer, diagnostic.section) == ("config.json", "rerank")

    result = CliRunner().invoke(cli, ["config", "unset", "rerank.max_pool"])
    assert result.exit_code == 0, result.output
    config = _load()
    assert config.load_diagnostics == ()
    assert config.rerank.max_pool == default + 100


@pytest.mark.parametrize("extra", [{}, {"max_pool": 250}], ids=["alone", "with-another-key"])
async def test_a_web_reset_saved_later_removes_the_entry(
    path: Path, app, client, monkeypatch: pytest.MonkeyPatch, extra: dict[str, int]
) -> None:
    """``POST /api/config/save`` names no field, so the edit shows only as a difference."""
    default = Mem2MemConfig().rerank.oversample
    _write(path, {"rerank": {"enabled": False, "oversample": 3.5}, "indexing": MIGRATED})
    _fragment(path, REJECTED)
    app.state.config = hot_reload._build_fresh_config()
    hot_reload.initialize_reload_state(app)
    monkeypatch.setattr("memtomem.web.routes.system.create_reranker", lambda _: None)

    response = await client.patch("/api/config", json={"rerank": {"oversample": default, **extra}})
    assert response.status_code == 200, response.text
    response = await client.post("/api/config/save")
    assert response.status_code == 200, response.text

    assert _disk(path)["rerank"] == {"enabled": False, **extra}
