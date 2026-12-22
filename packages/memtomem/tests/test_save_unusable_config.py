"""A save leaves a ``config.json`` it cannot merge into as it is (#4339)."""

from __future__ import annotations

import errno
import json
import logging
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from click.testing import CliRunner

from memtomem import config as cfg_mod
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig, UnusableConfigFileError, save_config_overrides
from memtomem.config_signature import build_fresh_config
from memtomem.server.tools import status_config
from memtomem.web import hot_reload

from .helpers import write_new_revision
from .test_embedding_reset_cmd import _counts, _meta, _stamp_1024
from .test_mcp_config_save_rollback import install_app
from .test_web_hot_reload import _write_fragment, app as app, client as client, home as home

_SHAPES = {
    "syntax": (b'{"embedding": {"provider": "none"},}', "not valid JSON"),
    "empty": (b"", "not valid JSON"),
    "utf8": (b'{"mmr": "\xff"}', "not valid JSON"),
    "root": (b"[]", "not a JSON object"),
    "section": (b'{"embedding": "onnx", "mmr": {"enabled": true}}', "[embedding] not a JSON"),
    "null": (b'{"search": null}', "[search] not a JSON object"),
    "two": (b'{"mmr": [], "indexing": 1}', "[mmr], [indexing] not a JSON object"),
}
_shapes = pytest.mark.parametrize(("content", "reason"), _SHAPES.values(), ids=_SHAPES)

posix_not_root = pytest.mark.skipif(
    os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="needs POSIX permissions that apply to this user",
)


@pytest.fixture
def path(home: Path) -> Path:
    target = home / ".memtomem" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _edited() -> Mem2MemConfig:
    config = Mem2MemConfig()
    config.search.default_top_k = 7
    return config


def _leftovers(path: Path) -> list[str]:
    return [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")]


# ── The save ────────────────────────────────────────────────────────────────


@_shapes
def test_save_refuses_and_keeps_the_bytes(path: Path, content: bytes, reason: str) -> None:
    path.write_bytes(content)

    with pytest.raises(UnusableConfigFileError) as caught:
        save_config_overrides(_edited())

    assert reason in str(caught.value)
    assert str(caught.value).startswith("config.json was left unchanged")
    assert str(path.parent) not in str(caught.value)
    assert path.read_bytes() == content
    assert _leftovers(path) == []


@pytest.mark.parametrize(
    ("before", "kept"),
    [
        (None, {}),
        ({}, {}),
        ({"nope": "x"}, {"nope": "x"}),
        # A section that is an object but fails validation can be repaired by a save.
        ({"rerank": {"min_pool": 100, "max_pool": 10}}, {}),
    ],
    ids=["missing", "empty-object", "unknown-key", "rejected-section"],
)
def test_save_still_writes(path: Path, before: dict | None, kept: dict) -> None:
    if before is not None:
        path.write_text(json.dumps(before), encoding="utf-8")

    save_config_overrides(_edited())

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["search"] == {"default_top_k": 7}
    assert {key: saved[key] for key in kept} == kept


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
def test_other_load_problems_do_not_block_a_save(path: Path, layer: str) -> None:
    """A section that failed validation, and a broken fragment, which a save never writes."""
    if layer == "config.json":
        path.write_text('{"rerank": {"min_pool": 100, "max_pool": 10}}', encoding="utf-8")
    else:
        (path.parent / "config.d").mkdir()
        (path.parent / "config.d" / "10.json").write_text("{", encoding="utf-8")
    config = build_fresh_config(migrate=False, strict_overrides=False)
    assert [entry.layer for entry in config.load_diagnostics] == [layer]
    config.search.default_top_k = 7

    save_config_overrides(config)

    assert json.loads(path.read_text(encoding="utf-8"))["search"] == {"default_top_k": 7}


@posix_not_root
def test_save_refuses_an_unreadable_file(path: Path) -> None:
    path.write_text('{"mmr": {"enabled": true}}', encoding="utf-8")
    path.chmod(0)
    try:
        with pytest.raises(UnusableConfigFileError, match="cannot be used: could not be read"):
            save_config_overrides(_edited())
    finally:
        path.chmod(0o600)
    assert json.loads(path.read_text(encoding="utf-8")) == {"mmr": {"enabled": True}}


@posix_not_root
def test_save_does_not_replace_a_link_whose_target_is_denied(path: Path, tmp_path: Path) -> None:
    closed = tmp_path / "closed"
    closed.mkdir()
    (closed / "real.json").write_text('{"mmr": {"enabled": true}}', encoding="utf-8")
    path.symlink_to(closed / "real.json")
    closed.chmod(0)
    try:
        with pytest.raises(UnusableConfigFileError, match="could not be read"):
            save_config_overrides(_edited())
    finally:
        closed.chmod(0o700)
    assert path.is_symlink()


def _fail_probe(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    real = cfg_mod.stat_if_present

    def probe(target: Path) -> os.stat_result | None:
        if target == path:
            raise OSError(errno.EIO, "Input/output error")
        return real(target)

    monkeypatch.setattr(cfg_mod, "stat_if_present", probe)


def test_an_io_error_refuses_the_save_and_not_the_load(
    path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    path.write_text("{}", encoding="utf-8")
    _fail_probe(monkeypatch, path)

    with pytest.raises(UnusableConfigFileError, match="could not be read: Input/output error"):
        save_config_overrides(_edited())
    with caplog.at_level(logging.WARNING, logger="memtomem.config"):
        build_fresh_config(strict_overrides=False)

    assert "Skipped saving the auto_discover migration" in caplog.text
    assert path.read_text(encoding="utf-8") == "{}"


# ── The auto_discover migration writes the same file ────────────────────────


@pytest.mark.parametrize(
    "content", ['{"indexing": "x"}', '{"embedding": "onnx"}'], ids=["indexing", "other-section"]
)
def test_migration_keeps_an_unusable_file(
    path: Path, content: str, caplog: pytest.LogCaptureFixture
) -> None:
    path.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="memtomem.config"):
        config = build_fresh_config(strict_overrides=False)

    assert path.read_text(encoding="utf-8") == content
    assert config.indexing.auto_discover is False
    assert "Skipped saving the auto_discover migration" in caplog.text
    assert "Migrated auto_discover" not in caplog.text


def test_migration_reports_a_real_write(path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path.write_text("{}", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="memtomem.config"):
        build_fresh_config(strict_overrides=False)

    assert json.loads(path.read_text(encoding="utf-8"))["indexing"]["auto_discover"] is False
    assert "Migrated auto_discover" in caplog.text


# ── CLI and MCP ─────────────────────────────────────────────────────────────


@_shapes
def test_config_set_refuses(path: Path, content: bytes, reason: str) -> None:
    """The files leave ``auto_discover`` at its default, so the migration runs first."""
    path.write_bytes(content)

    result = CliRunner().invoke(cli, ["config", "set", "search.default_top_k", "7"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "->" not in result.stdout
    if b"\xff" not in content:  # refused by the load, with the codec's own message
        assert "config.json was left unchanged" in result.stdout
        assert reason in result.stdout
    assert path.read_bytes() == content


async def test_mcp_refuses_and_says_to_restart(path: Path, monkeypatch) -> None:
    config = build_fresh_config(migrate=False)
    install_app(monkeypatch, config)
    before = config.model_dump()
    path.write_text('{"embedding": "onnx"}', encoding="utf-8")

    reply = await status_config.mem_config("search.default_top_k", "17", persist=True)

    assert reply == (
        "Failed to persist config: config.json was left unchanged because it cannot be used: "
        "[embedding] not a JSON object. Fix the file or move it away first. Runtime change rolled "
        "back. Once the file is usable, restart the MCP server before saving again."
    )
    assert config.model_dump() == before
    assert path.read_text(encoding="utf-8") == '{"embedding": "onnx"}'


# ── Web ─────────────────────────────────────────────────────────────────────


def _start_on_disk(app) -> None:
    """Load what is on disk the way ``mm web`` does at startup."""
    app.state.config = build_fresh_config(migrate=False, strict_overrides=False)
    hot_reload.initialize_reload_state(app)


@pytest.mark.parametrize("operation", ["patch", "save", "add", "remove"])
@pytest.mark.parametrize("shape", ["syntax", "root", "section"])
async def test_web_save_answers_409(operation, shape, path, home, app, client, monkeypatch) -> None:
    first, second, third = (home / name for name in ("first", "second", "third"))
    for directory in (first, second, third):
        directory.mkdir()
    _write_fragment(home, "10.json", {"indexing": {"memory_dirs": [str(first), str(second)]}})
    content, reason = _SHAPES[shape]
    path.write_bytes(content)
    _start_on_disk(app)
    app.state.file_watcher = AsyncMock()
    before = app.state.config.model_dump()
    writer = MagicMock(side_effect=save_config_overrides)
    monkeypatch.setattr("memtomem.web.routes.system.save_config_overrides", writer)

    # Twice: the first refusal must not leave a reload error that answers the second.
    for attempt in (1, 2):
        if operation == "patch":
            response = await client.patch(
                "/api/config?persist=true", json={"search": {"default_top_k": 20}}
            )
        elif operation == "save":
            response = await client.post("/api/config/save")
        elif operation == "add":
            response = await client.post(
                "/api/memory-dirs/add", json={"path": str(third), "auto_index": False}
            )
        else:
            response = await client.post("/api/memory-dirs/remove", json={"path": str(second)})

        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert reason in detail
        assert str(home) not in detail
        assert writer.call_count == attempt

    assert app.state.config.model_dump() == before
    assert path.read_bytes() == content
    app.state.file_watcher.reconfigure.assert_not_called()


async def test_web_refusal_closes_the_unused_reranker(path, app, client, monkeypatch) -> None:
    path.write_text("[]", encoding="utf-8")
    _start_on_disk(app)
    candidate = MagicMock(close=AsyncMock())
    monkeypatch.setattr("memtomem.web.routes.system.create_reranker", lambda _: candidate)
    monkeypatch.setattr("memtomem.web.routes.system._validate_reranker_ready", AsyncMock())

    response = await client.patch("/api/config?persist=true", json={"rerank": {"enabled": True}})

    assert response.status_code == 409, response.text
    candidate.close.assert_awaited_once()


async def test_web_loads_a_repaired_file_before_it_saves(path, app, client) -> None:
    path.write_text("[]", encoding="utf-8")
    _start_on_disk(app)
    assert (await client.post("/api/config/save")).status_code == 409
    write_new_revision(path, '{"search": {"default_top_k": 37}}')

    response = await client.patch("/api/config?persist=true", json={"mmr": {"enabled": True}})

    assert response.status_code == 200, response.text
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["search"] == {"default_top_k": 37}
    assert saved["mmr"] == {"enabled": True}


# ── The file is usable again, but the config was loaded without it ──────────

_GOOD = {
    "search": {"default_top_k": 37},
    "indexing": {"memory_dirs": ["/vault"], "auto_discover": False},
}


@posix_not_root
async def test_web_save_after_a_permission_repair_keeps_the_file(path, app, client) -> None:
    """``chmod`` leaves the mtime alone, so nothing triggers a reload."""
    path.write_text(json.dumps(_GOOD), encoding="utf-8")
    path.chmod(0)
    try:
        _start_on_disk(app)
    finally:
        path.chmod(0o600)

    response = await client.patch("/api/config?persist=true", json={"mmr": {"enabled": True}})

    assert response.status_code == 409, response.text
    assert "restart the server" in response.json()["detail"]
    assert json.loads(path.read_text(encoding="utf-8")) == _GOOD


@pytest.mark.parametrize("broken", ["{", '{"search": "x"}'], ids=["file", "section"])
async def test_mcp_does_not_save_its_fallback_values_over_a_repaired_file(
    broken, path, monkeypatch
) -> None:
    path.write_text(broken, encoding="utf-8")
    install_app(monkeypatch, build_fresh_config(migrate=False, strict_overrides=False))
    path.write_text(json.dumps(_GOOD), encoding="utf-8")

    reply = await status_config.mem_config("mmr.enabled", "true", persist=True)

    assert "loaded while it could not be used" in reply
    assert "restart the MCP server" in reply
    assert json.loads(path.read_text(encoding="utf-8")) == _GOOD


def test_config_set_keeps_the_file_when_only_its_first_read_failed(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path.write_text(json.dumps(_GOOD), encoding="utf-8")
    real, failed = Path.read_text, []

    def read_text(self: Path, *args, **kwargs) -> str:
        if self == path and not failed:
            failed.append(self)
            raise OSError(errno.EIO, "Input/output error")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    result = CliRunner().invoke(cli, ["config", "set", "mmr.enabled", "true"])

    assert failed
    assert result.exit_code == 1, result.output
    assert "Run the command again" in result.stdout
    assert json.loads(real(path, encoding="utf-8")) == _GOOD


# ── The reset that relies on the file staying broken (#4336) ────────────────


def test_a_refused_save_leaves_the_embedding_reset_refusing(path: Path) -> None:
    db_path = path.parent / "memtomem.db"
    _stamp_1024(db_path, content="chunk")
    before = _meta(db_path)
    path.write_text('{"embedding": "onnx"}', encoding="utf-8")
    runner = CliRunner()

    assert runner.invoke(cli, ["config", "set", "search.default_top_k", "7"]).exit_code == 1
    reset = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert reset.exit_code == 1, reset.output
    assert "no vectors were deleted" in reset.stderr
    assert _counts(db_path) == (1, 1)
    assert _meta(db_path) == before
