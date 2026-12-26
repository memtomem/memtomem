"""No save writes ``Infinity`` or ``NaN``, which are not JSON, to ``config.json`` (#4462)."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner, Result

from memtomem import config as cfg_mod
from memtomem.cli import cli
from memtomem.config import (
    UnusableConfigFileError,
    _atomic_write_json,
    save_config_overrides,
)
from memtomem.config_signature import build_fresh_config
from memtomem.server.tools import status_config

from .test_mcp_config_save_rollback import install_app
from .test_web_hot_reload import app as app, client as client, home as home

_INF = float("inf")
_MIGRATED = '"indexing": {"auto_discover": false}'
_UNMANAGED = f'{{{_MIGRATED}, "storage": {{"collection_x": 1e400}}}}'
_SET_OTHER = ("config", "set", "search.default_top_k", "7")


@pytest.fixture
def path(home: Path) -> Path:
    target = home / ".memtomem" / "config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _mm(*args: str) -> Result:
    return CliRunner().invoke(cli, list(args))


def _strict(path: Path) -> Any:
    def refuse(token: str) -> None:
        raise AssertionError(f"{token} is not JSON")

    return json.loads(path.read_text(encoding="utf-8"), parse_constant=refuse)


def _assert_refused(result: Result, *names: str) -> None:
    """A clean exit with the message, not an exception that escaped the command."""
    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit)
    assert "config.json was left unchanged because" in result.output
    for name in names:
        assert name in result.output


# ── The writer ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("number", [_INF, -_INF, math.nan], ids=["inf", "-inf", "nan"])
@pytest.mark.parametrize(
    "shape",
    [
        lambda n: {"storage": {"sqlite_path": n}},
        lambda n: {"storage": {"sqlite_path": [1, {"c": n}]}},
        lambda n: {"storage": {"sqlite_path": {n}}},
    ],
    ids=["value", "list", "set"],
)
def test_writer_refuses_before_it_creates_anything(
    path: Path, monkeypatch: pytest.MonkeyPatch, shape: Any, number: float
) -> None:
    def no_temp_file(*args: object, **kwargs: object) -> None:
        raise AssertionError("a temp file was created")

    monkeypatch.setattr("tempfile.mkstemp", no_temp_file)
    target = path.parent / "absent" / "config.json"

    with pytest.raises(UnusableConfigFileError) as caught:
        _atomic_write_json(target, shape(number))

    assert "which JSON cannot, in storage.sqlite_path. " in str(caught.value)
    assert str(path.parent) not in str(caught.value)
    assert not target.parent.exists()


def test_writer_names_three_settings(path: Path) -> None:
    fields = ("default_top_k", "rrf_k", "cache_ttl", "tokenizer")
    with pytest.raises(UnusableConfigFileError) as caught:
        _atomic_write_json(path, {"search": dict.fromkeys(fields, _INF)})

    assert "in search.default_top_k, search.rrf_k, search.cache_ttl and more. " in str(caught.value)


@pytest.mark.parametrize(
    ("data", "shown"),
    [
        ({"webhook": {"url": {"https://h/SECRET": _INF}}}, "webhook.url"),
        ({"webhook": {"url.https://h/SECRET": _INF, "SECRET": _INF}}, "unknown keys in webhook"),
        ({"webhook": [{"url": {"SECRET": _INF}}]}, "webhook"),
        ({"SECRET": {"x": _INF}, "\x1b[2J\ud800": _INF}, "unknown sections"),
    ],
)
def test_message_shows_no_text_from_the_file(path: Path, data: dict[str, Any], shown: str) -> None:
    with pytest.raises(UnusableConfigFileError) as caught:
        _atomic_write_json(path, data)

    assert f"which JSON cannot, in {shown}. " in str(caught.value)


def test_writer_passes_on_another_serialization_error(path: Path) -> None:
    class FailsOnce:
        calls = 0

        def __str__(self) -> str:
            self.calls += 1
            if self.calls == 1:
                raise ValueError("boom")
            return "x"

    with pytest.raises(ValueError) as caught:
        _atomic_write_json(path, {"a": {"b": FailsOnce()}})

    # Not ``match=``: it also reads the notes that ``json`` adds from Python 3.14.
    assert caught.value.args == ("boom",)
    assert not path.exists()


def test_writer_keeps_the_format(path: Path) -> None:
    data = {"a": {"f": 1.5, "s": "Infinity", "p": Path("x"), "t": {"b", "a"}}, "b": "한"}

    _atomic_write_json(path, data)

    expected = path.with_name("expected.json")
    with expected.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=cfg_mod._json_default)
    assert path.read_bytes() == expected.read_bytes()


# ── Saves through the CLI ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "env", "name"),
    [
        ('"storage": {"collection_x": 1e400}', {}, "unknown keys in storage"),
        ('"storage": {"collection_x": Infinity}', {}, "unknown keys in storage"),
        ('"storage": {"collection_x": -Infinity}', {}, "unknown keys in storage"),
        ('"storage": {"collection_x": NaN}', {}, "unknown keys in storage"),
        ('"storage": {"list_x": [1, 1e400]}', {}, "unknown keys in storage"),
        ('"rerank": {"min_pool": 1e400}', {"MEMTOMEM_RERANK__MIN_POOL": "20"}, "rerank.min_pool"),
        (
            '"rerank": {"min_pool": 100, "max_pool": 10, "oversample": 1e400}',
            {},
            "rerank.oversample",
        ),
        ('"decay": {"half_life_days": Infinity}', {}, "decay.half_life_days"),
    ],
    ids=["1e400", "inf", "-inf", "nan", "list", "env-shadowed", "rejected-section", "in-use"],
)
def test_config_set_leaves_the_file(
    path: Path, monkeypatch: pytest.MonkeyPatch, body: str, env: dict[str, str], name: str
) -> None:
    content = f"{{{_MIGRATED}, {body}}}".encode()
    path.write_bytes(content)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    _assert_refused(_mm(*_SET_OTHER), name)

    assert path.read_bytes() == content


def test_config_set_and_unset_repair_the_file(path: Path) -> None:
    path.write_text(
        f'{{{_MIGRATED}, "decay": {{"half_life_days": 1e400}}, "mmr": {{"lambda_param": 1e400}}}}',
        encoding="utf-8",
    )
    result = _mm("config", "unset", "decay.half_life_days", "mmr.lambda_param")
    assert result.exit_code == 0, result.output
    assert _strict(path) == {"indexing": {"auto_discover": False}}

    path.write_text(f'{{{_MIGRATED}, "decay": {{"half_life_days": 1e400}}}}', encoding="utf-8")
    result = _mm("config", "set", "decay.half_life_days", "12")
    assert result.exit_code == 0, result.output
    assert _strict(path)["decay"] == {"half_life_days": 12.0}


def test_config_unset(path: Path) -> None:
    content = b'{"mmr": {"enabled": true}, "decay": {"half_life_days": 1e400}}'
    path.write_bytes(content)
    _assert_refused(_mm("config", "unset", "mmr.enabled"), "decay.half_life_days")
    assert path.read_bytes() == content

    path.write_text('{"decay": {"half_life_days": 1e400}}', encoding="utf-8")
    assert _mm("config", "unset", "decay.half_life_days").exit_code == 0
    assert not path.exists()


def test_nan_from_a_fragment_is_not_copied(path: Path) -> None:
    """NaN is unequal to itself, so a save of every setting takes it for an edit."""
    content = f"{{{_MIGRATED}}}".encode()
    path.write_bytes(content)
    (path.parent / "config.d").mkdir()
    (path.parent / "config.d" / "10.json").write_text(
        '{"decay": {"half_life_days": NaN}}', encoding="utf-8"
    )

    with pytest.raises(UnusableConfigFileError, match="decay.half_life_days"):
        save_config_overrides(build_fresh_config(migrate=False))
    assert path.read_bytes() == content

    assert _mm(*_SET_OTHER).exit_code == 0
    assert "decay" not in _strict(path)


# ── The one setting that took such a number ─────────────────────────────────


@pytest.mark.parametrize("value", ["inf", "1e400", "nan"])
@pytest.mark.parametrize("content", [b"{}", f"{{{_MIGRATED}}}".encode()], ids=["pending", "done"])
def test_config_set_refuses_the_value(path: Path, content: bytes, value: str) -> None:
    """Before the ``auto_discover`` migration, which writes the file on its own."""
    path.write_bytes(content)

    result = _mm("config", "set", "decay.half_life_days", value)

    assert result.exit_code == 1
    assert "must be a finite number" in result.output
    assert path.read_bytes() == content


@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("value", ["inf", "1e400", "nan"])
async def test_mem_config_refuses_the_value(
    path: Path, monkeypatch: pytest.MonkeyPatch, value: str, persist: bool
) -> None:
    config = build_fresh_config(migrate=False)
    install_app(monkeypatch, config)

    response = await status_config.mem_config("decay.half_life_days", value, persist=persist)

    assert "must be a finite number" in response
    assert config.decay.half_life_days == 30.0
    assert not path.exists()


@pytest.mark.parametrize("persist", ["false", "true"])
@pytest.mark.parametrize("value", ['"inf"', "1e400", '"nan"'])
async def test_web_patch_refuses_the_value(
    path: Path, app, client, value: str, persist: str
) -> None:
    body = f'{{"decay": {{"half_life_days": {value}, "enabled": true}}}}'

    response = await client.patch(
        f"/api/config?persist={persist}",
        content=body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["rejected"] == ["decay.half_life_days: must be a finite number"]
    assert app.state.config.decay.enabled is True
    assert app.state.config.decay.half_life_days == 30.0
    if persist == "true":
        assert _strict(path)["decay"] == {"enabled": True}
    else:
        assert not path.exists()


def test_a_saved_value_still_loads(path: Path) -> None:
    path.write_text(f'{{{_MIGRATED}, "decay": {{"half_life_days": Infinity}}}}', encoding="utf-8")

    assert build_fresh_config().decay.half_life_days == _INF


# ── The other writers ───────────────────────────────────────────────────────


def test_a_pending_migration_does_not_stop_a_load(
    path: Path, home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (home / ".codex" / "memories").mkdir(parents=True)
    content = b'{"storage": {"collection_x": 1e400}}'
    path.write_bytes(content)

    with caplog.at_level(logging.WARNING):
        config = build_fresh_config()

    assert config.indexing.auto_discover is False
    assert "auto_discover migration" in caplog.text
    assert "infinity or NaN, which JSON cannot, in unknown keys in storage" in caplog.text
    assert path.read_bytes() == content


def _init(home: Path, *extra: str) -> Result:
    argv = ["init", "--non-interactive", "--provider", "none", "--mcp", "skip"]
    return _mm(*argv, "--memory-dir", str(home / "notes"), *extra)


def test_init_refuses_before_the_backup_and_the_directory(
    path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b'{"namespace": [], "storage": {"collection_x": 1e400}}'
    path.write_bytes(content)
    deferred: list[object] = []
    monkeypatch.setattr("memtomem.cli.init_cmd._apply_deferred_wizard_writes", deferred.append)

    _assert_refused(_init(home), "unknown keys in storage")
    assert deferred == []

    assert path.read_bytes() == content
    assert list(path.parent.glob("config.json.bak-*")) == []
    assert not (home / "notes").exists()


def test_init_overwrites_the_number(path: Path, home: Path) -> None:
    path.write_text('{"search": {"default_top_k": 1e400}}', encoding="utf-8")

    result = _init(home)

    assert result.exit_code == 0, result.output
    assert _strict(path)["search"]["default_top_k"] == 10


def test_init_fresh_drops_the_number(path: Path, home: Path) -> None:
    path.write_text('{"mmr": {"lambda_param": 1e400}}', encoding="utf-8")

    result = _init(home, "--fresh")

    assert result.exit_code == 0, result.output
    assert "mmr" not in _strict(path)


def test_init_ends_cleanly_when_only_the_write_refuses(
    path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b'{"storage": {"collection_x": 1e400}}'
    path.write_bytes(content)
    checks: list[object] = []
    real = cfg_mod.refuse_nonfinite_numbers

    def skip_the_first(data: object, target: Path) -> None:
        checks.append(data)
        if len(checks) > 1:
            real(data, target)

    monkeypatch.setattr(cfg_mod, "refuse_nonfinite_numbers", skip_the_first)

    _assert_refused(_init(home), "unknown keys in storage")
    assert path.read_bytes() == content


def test_mem_init_registers_after_the_repair(
    path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = home / "proj"
    (root / ".git").mkdir(parents=True)
    monkeypatch.chdir(root)
    path.write_text(_UNMANAGED, encoding="utf-8")
    argv = ("mem", "init", "--scope", "project_shared", "--confirm-project-shared")

    _assert_refused(_mm(*argv), "unknown keys in storage")
    assert path.read_text(encoding="utf-8") == _UNMANAGED

    path.write_text(f"{{{_MIGRATED}}}", encoding="utf-8")
    result = _mm(*argv)
    assert result.exit_code == 0, result.output
    assert len(_strict(path)["indexing"]["project_memory_dirs"]) == 1


async def test_mem_config_rolls_back(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path.write_text(_UNMANAGED, encoding="utf-8")
    config = build_fresh_config(migrate=False)
    install_app(monkeypatch, config)

    response = await status_config.mem_config("search.default_top_k", "7", persist=True)

    assert "infinity or NaN, which JSON cannot, in unknown keys in storage" in response
    assert "Runtime change rolled back" in response
    assert config.search.default_top_k == 10
    assert path.read_text(encoding="utf-8") == _UNMANAGED


@pytest.mark.parametrize("route", ["patch", "save", "add", "remove"])
async def test_web_answers_409(path: Path, home: Path, app, client, route: str) -> None:
    dirs = [home / "one", home / "two"]
    for directory in dirs:
        directory.mkdir()
    content = json.dumps(
        {
            "indexing": {"auto_discover": False, "memory_dirs": [str(d) for d in dirs]},
            "storage": {"collection_x": _INF},
        }
    )
    path.write_text(content, encoding="utf-8")

    if route == "patch":
        response = await client.patch(
            "/api/config?persist=true", json={"search": {"default_top_k": 7}}
        )
    elif route == "save":
        response = await client.post("/api/config/save")
    elif route == "add":
        response = await client.post("/api/memory-dirs/add", json={"path": str(home / "three")})
    else:
        response = await client.post(
            "/api/memory-dirs/remove", json={"path": str(dirs[0]), "delete_chunks": True}
        )

    assert response.status_code == 409, response.text
    assert "in unknown keys in storage. Set a finite number" in response.json()["detail"]
    assert str(home) not in response.json()["detail"]
    assert path.read_text(encoding="utf-8") == content
    config = app.state.config
    assert config.search.default_top_k == 10
    assert [Path(d).resolve() for d in config.indexing.memory_dirs] == [d.resolve() for d in dirs]
    app.state.storage.delete_by_source.assert_not_called()
    app.state.index_engine.index_path.assert_not_called()
