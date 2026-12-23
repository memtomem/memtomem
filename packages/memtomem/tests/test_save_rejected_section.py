"""A save keeps a ``config.json`` section that failed validation (#4363).

The load ignores such a section, so the running config holds fallback values
for it. Nothing may write those over what the user has in the file.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.config import UnusableConfigFileError, save_config_overrides
from memtomem.config_signature import build_fresh_config
from memtomem.server.tools import status_config
from memtomem.web import hot_reload

from .helpers import write_new_revision
from .test_mcp_config_save_rollback import install_app
from .test_web_hot_reload import _write_fragment, app as app, client as client, home as home

INDEXING = {
    "memory_dirs": ["/vault"],
    "auto_discover": False,
    "min_chunk_tokens": 256,
    "max_chunk_tokens": 128,
}
RERANK = {"enabled": False, "min_pool": 100, "max_pool": 10}
MIGRATED = {"indexing": {"auto_discover": False}}
E5 = {"provider": "onnx", "model": "intfloat/multilingual-e5-small", "dimension": 384}
E5_REJECTED = {**E5, "dimension": 1024}
TOP_K = {"search": {"default_top_k": 7}}


@pytest.fixture
def path(home: Path) -> Path:
    target = home / ".memtomem" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _write(path: Path, data: dict) -> None:
    write_new_revision(path, json.dumps(data))


def _disk(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load():
    return build_fresh_config(migrate=False, strict_overrides=False)


def _set(key: str, value: str):
    return CliRunner().invoke(cli, ["config", "set", key, value])


# ── A save of another section ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "before",
    [
        {"indexing": INDEXING, "mmr": {"enabled": True}},
        {"rerank": RERANK, **MIGRATED},
        {"indexing": INDEXING, "rerank": RERANK},
        # Valid itself, but its defaults follow the profile that is not in use.
        {"embedding": E5_REJECTED, "indexing": {"auto_discover": False, "max_chunk_tokens": 512}},
    ],
    ids=["indexing", "rerank", "two", "embedding"],
)
def test_another_setting_leaves_the_section_as_it_is(path: Path, before: dict) -> None:
    _write(path, before)

    result = _set("search.default_top_k", "7")

    assert result.exit_code == 0, result.output
    assert _disk(path) == {**before, **TOP_K}


def test_a_kept_section_keeps_its_path_spelling(home: Path, path: Path) -> None:
    before = {"indexing": {**INDEXING, "memory_dirs": [str(home / "vault")]}}
    _write(path, before)

    assert _set("search.default_top_k", "7").exit_code == 0

    assert _disk(path) == {**before, **TOP_K}


def test_an_environment_value_is_not_written_into_the_section(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMTOMEM_RERANK__OVERSAMPLE", "4.5")
    _write(path, {"rerank": RERANK, **MIGRATED})

    assert _set("search.default_top_k", "7").exit_code == 0

    assert _disk(path) == {"rerank": RERANK, **MIGRATED, **TOP_K}


@pytest.mark.parametrize("changed", [None, {"search.default_top_k"}], ids=["unnamed", "named"])
@pytest.mark.parametrize(
    ("loaded", "now"),
    [
        (INDEXING, {**INDEXING, "max_chunk_tokens": 1024}),
        (INDEXING, INDEXING),
    ],
    ids=["repaired-since", "same"],
)
def test_the_running_config_does_not_overwrite_the_file(
    path: Path, loaded: dict, now: dict, changed: set[str] | None
) -> None:
    _write(path, {"indexing": loaded})
    config = _load()
    _write(path, {"indexing": now})
    config.search.default_top_k = 7

    save_config_overrides(config, changed=changed)

    assert _disk(path) == {"indexing": now, **TOP_K}


def test_a_section_broken_after_the_load_is_kept(path: Path) -> None:
    _write(path, {"indexing": {"memory_dirs": ["/old"], "auto_discover": False}})
    config = _load()
    _write(path, {"indexing": INDEXING})
    config.search.default_top_k = 7

    save_config_overrides(config, changed={"search.default_top_k"})

    assert _disk(path) == {"indexing": INDEXING, **TOP_K}


def test_an_edit_the_caller_did_not_name_is_refused(path: Path) -> None:
    """It cannot be told apart from the fallback values, and must not vanish silently."""
    _write(path, {"indexing": INDEXING})
    config = _load()
    config.indexing.max_chunk_tokens = 700

    with pytest.raises(UnusableConfigFileError, match=r"\[indexing\] section failed validation"):
        save_config_overrides(config)

    assert _disk(path) == {"indexing": INDEXING}


# ── indexing while embedding is rejected ────────────────────────────────────


def _beside_rejected_embedding(path: Path, loaded_max: int = 512):
    before = {
        "embedding": E5_REJECTED,
        "indexing": {"memory_dirs": ["/vault"], "auto_discover": False, "max_chunk_tokens": 512},
    }
    _write(path, {**before, "indexing": {**before["indexing"], "max_chunk_tokens": loaded_max}})
    config = _load()
    _write(path, before)
    return before, config


def test_an_older_indexing_value_does_not_replace_the_file(path: Path) -> None:
    before, config = _beside_rejected_embedding(path, loaded_max=600)

    save_config_overrides(config, changed={"search.default_top_k"})

    assert _disk(path) == before


def test_runtime_values_are_not_mixed_into_indexing(path: Path) -> None:
    """600 fits the running maximum of 700, not the 512 in the file."""
    before, config = _beside_rejected_embedding(path)
    config.indexing.max_chunk_tokens = 700
    config.indexing.target_chunk_tokens = 600

    save_config_overrides(config, changed={"search.default_top_k"})
    assert _disk(path) == before

    with pytest.raises(UnusableConfigFileError) as caught:
        save_config_overrides(config, changed={"indexing.target_chunk_tokens"})
    assert "is not valid with this change. Fix" in str(caught.value)
    assert _disk(path) == before

    save_config_overrides(config, changed={"indexing.max_chunk_tokens"})
    assert _disk(path)["indexing"] == {**before["indexing"], "max_chunk_tokens": 700}


def test_read_only_roots_in_the_file_refuse_without_a_path(path: Path) -> None:
    """With these the load raises instead of recording the rejection."""
    before, config = _beside_rejected_embedding(path)
    before["indexing"]["read_only_memory_dirs"] = ["/protected"]
    _write(path, before)
    config.indexing.target_chunk_tokens = 600

    with pytest.raises(UnusableConfigFileError) as caught:
        save_config_overrides(config, changed={"indexing.target_chunk_tokens"})

    assert str(path.parent) not in str(caught.value)
    assert _disk(path) == before


# ── Repair with mm config set ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "value", "section"),
    [
        # The default, so nothing is stored for it.
        ("indexing.max_chunk_tokens", "512", {"max_chunk_tokens": None}),
        ("indexing.max_chunk_tokens", "700", {"max_chunk_tokens": 700}),
    ],
    ids=["default-value", "other-value"],
)
def test_config_set_repairs_and_keeps_the_rest(
    path: Path, key: str, value: str, section: dict
) -> None:
    _write(path, {"indexing": INDEXING})

    result = _set(key, value)

    assert result.exit_code == 0, result.output
    expected = {k: v for k, v in {**INDEXING, **section}.items() if v is not None}
    assert _disk(path) == {"indexing": expected}
    fresh = _load()
    assert fresh.load_diagnostics == ()
    assert [Path(p) for p in fresh.indexing.memory_dirs] == [Path("/vault")]


@pytest.mark.parametrize(
    ("before", "key", "value", "reason"),
    [
        ({"indexing": INDEXING}, "indexing.min_chunk_tokens", "0", "target_chunk_tokens (384)"),
        # No indexing section, so the legacy migration would write one.
        ({"rerank": RERANK}, "rerank.enabled", "true", "rerank.max_pool (10)"),
        (
            {"embedding": E5, "indexing": {**INDEXING, "hard_max_chunk_tokens": 0}},
            "indexing.max_chunk_tokens",
            "512",
            "E5 requires exact chunk budgets",
        ),
    ],
    ids=["second-conflict", "unrelated-field", "e5-profile"],
)
def test_config_set_refuses_what_does_not_repair(
    path: Path, before: dict, key: str, value: str, reason: str
) -> None:
    _write(path, before)
    content = path.read_bytes()

    result = _set(key, value)

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "is not valid with this change" in result.stdout
    assert reason in result.stdout
    assert path.read_bytes() == content


# ── The auto_discover migration ─────────────────────────────────────────────


def test_the_migration_leaves_a_rejected_section_alone(home: Path, path: Path) -> None:
    (home / ".codex" / "memories").mkdir(parents=True)
    _write(path, {"indexing": INDEXING})
    content = path.read_bytes()
    unmigrated = _load().indexing.memory_dirs

    config = build_fresh_config(strict_overrides=False)

    assert path.read_bytes() == content
    assert config.indexing.memory_dirs == unmigrated


def test_a_rejected_fragment_does_not_stop_the_migration(home: Path, path: Path) -> None:
    (home / ".codex" / "memories").mkdir(parents=True)
    _write_fragment(home, "10.json", {"indexing": INDEXING})
    _write(path, {"indexing": {"memory_dirs": ["~/.memtomem/memories"]}})

    build_fresh_config(strict_overrides=False)

    assert _disk(path)["indexing"] == {
        "memory_dirs": ["~/.memtomem/memories", "~/.codex/memories"],
        "auto_discover": False,
    }


# ── MCP ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "loaded", [INDEXING, {"memory_dirs": ["/old"], "auto_discover": False}], ids=["same", "older"]
)
async def test_mcp_refuses_the_edit_and_keeps_the_section(loaded, path, monkeypatch) -> None:
    _write(path, {"indexing": loaded})
    config = _load()
    install_app(monkeypatch, config)
    _write(path, {"indexing": INDEXING})
    before = config.model_dump()

    # 512 is the default: the edit is invisible in the values alone.
    for value in ("512", "700"):
        reply = await status_config.mem_config("indexing.max_chunk_tokens", value, persist=True)
        assert "its [indexing] section failed validation" in reply
        assert "`mm config set`" in reply
        assert "restart the MCP server" in reply
        assert config.model_dump() == before
    reply = await status_config.mem_config("search.default_top_k", "7", persist=True)

    assert "(persisted to config.json)" in reply
    assert _disk(path) == {"indexing": INDEXING, **TOP_K}


# ── Web ─────────────────────────────────────────────────────────────────────


def _start_on_disk(app) -> None:
    app.state.config = _load()
    hot_reload.initialize_reload_state(app)


async def _patch(client, body: dict):
    return await client.patch("/api/config?persist=true", json=body)


async def _warned(client) -> list[str]:
    data = (await client.get("/api/config")).json()
    assert data["config_reload_error"] is None
    return sorted(warning["section"] for warning in data["config_load_warnings"])


async def test_web_saves_the_rest_and_refuses_the_section(home, path, app, client) -> None:
    before = {"indexing": INDEXING, "rerank": RERANK}
    _write(path, before)
    _start_on_disk(app)

    assert (await _patch(client, TOP_K)).status_code == 200
    assert (await client.post("/api/config/save")).status_code == 200
    assert _disk(path) == {**before, **TOP_K}

    runtime = app.state.config.model_dump()
    for response in (
        await _patch(client, {"indexing": {"max_chunk_tokens": 512}}),
        await _patch(client, {"search": {"default_top_k": 9}, "rerank": {"max_pool": 200}}),
        await client.post(
            "/api/memory-dirs/add", json={"path": str(home / "new"), "auto_index": False}
        ),
        await client.post("/api/memory-dirs/remove", json={"path": "/vault"}),
    ):
        assert response.status_code == 409, response.text
        assert "section failed validation. Fix" in response.json()["detail"]
        assert str(home) not in response.json()["detail"]
        assert app.state.config.model_dump() == runtime
    assert _disk(path) == {**before, **TOP_K}
    assert await _warned(client) == ["indexing", "rerank"]


async def test_web_refusal_closes_the_unused_reranker(path, app, client, monkeypatch) -> None:
    _write(path, {"rerank": RERANK})
    _start_on_disk(app)
    candidate = MagicMock(close=AsyncMock())
    monkeypatch.setattr("memtomem.web.routes.system.create_reranker", lambda _: candidate)
    monkeypatch.setattr("memtomem.web.routes.system._validate_reranker_ready", AsyncMock())

    response = await _patch(client, {"rerank": {"enabled": True}})

    assert response.status_code == 409, response.text
    candidate.close.assert_awaited_once()


@pytest.mark.parametrize("when", ["before", "during"])
async def test_web_loads_a_section_repaired_outside(when, path, app, client, monkeypatch) -> None:
    """During a save, too: the save keeps the repair but cannot apply it."""
    rejected = {"min_pool": 100, "max_pool": 10}
    repaired = {**rejected, "max_pool": 150}
    _write(path, {"rerank": rejected})
    _start_on_disk(app)
    if when == "before":
        _write(path, {"rerank": repaired})
    else:

        def racing(config, **kwargs):
            _write(path, {"rerank": repaired})
            return save_config_overrides(config, **kwargs)

        monkeypatch.setattr("memtomem.web.routes.system.save_config_overrides", racing)

    assert (await _patch(client, TOP_K)).status_code == 200
    monkeypatch.setattr("memtomem.web.routes.system.save_config_overrides", save_config_overrides)

    assert _disk(path) == {"rerank": repaired, **TOP_K}
    assert await _warned(client) == []
    assert app.state.config.rerank.min_pool == 100
    assert (await _patch(client, {"rerank": {"max_pool": 160}})).status_code == 200
    assert _disk(path)["rerank"]["min_pool"] == 100
