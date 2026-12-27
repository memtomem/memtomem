"""Every surface that shows a setting follows one rule for credentials (#4378)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx, set_home
from memtomem.cli import cli

MARKS = ("usermark", "passmark", "querymark", "hookmark", "publicmark", "secretmark")


def _url(path: str) -> str:
    return f"https://usermark:passmark@host.example/{path}?api_key=querymark"


CONFIG = {
    "embedding": {"base_url": _url("v1"), "api_key": "secretmark"},
    "llm": {"base_url": _url("v1"), "api_key": "secretmark"},
    "webhook": {"url": _url("hookmark"), "proxy": _url("hookmark"), "secret": "secretmark"},
    "session_trace": {
        "langfuse_public_key": "publicmark",
        "langfuse_secret_key": "secretmark",
        "langfuse_host": _url("v1"),
    },
}
ENDPOINT = "https://***@host.example/v1?***"
WEBHOOK = "https://***@host.example/***?***"


def shown(text: str) -> list[str]:
    return [mark for mark in MARKS if mark in text]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    (tmp_path / "notes").mkdir()
    (tmp_path / ".memtomem").mkdir()
    indexing = {"memory_dirs": [str(tmp_path / "notes")], "auto_discover": False}
    (tmp_path / ".memtomem" / "config.json").write_text(
        json.dumps({**CONFIG, "indexing": indexing}), encoding="utf-8"
    )
    return tmp_path


def _mm(*argv: str) -> str:
    result = CliRunner().invoke(cli, list(argv))
    assert result.exit_code == 0, result.output
    return result.output


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_config_show(home: Path, options: list[str]) -> None:
    output = _mm("config", "show", *options)
    assert not shown(output)
    assert output.count(ENDPOINT) == 3
    assert output.count(WEBHOOK) == 2


@pytest.mark.parametrize("name", ["langfuse_host", "langfuse_public_key", "langfuse_secret_key"])
def test_config_set_and_unset(home: Path, name: str) -> None:
    """``set`` shows the old and the new value; ``unset`` names only the key here.

    The secret key was masked before; it is here so that it stays so.
    """
    key = f"session_trace.{name}"
    replaced = _mm("config", "set", key, _url("v1") if name == "langfuse_host" else "secretmark2")
    removed = _mm("config", "unset", key)
    assert not shown(replaced + removed)
    assert ("https://***@host.example" if name == "langfuse_host" else "***") in replaced


@pytest.mark.parametrize("layer", ["environment", "fragment"])
def test_unset_shows_what_another_layer_supplies(
    home: Path, monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    path = home / ".memtomem" / "config.json"
    path.write_text("{}", encoding="utf-8")
    values = CONFIG["session_trace"]
    if layer == "environment":
        for name, value in values.items():
            monkeypatch.setenv(f"MEMTOMEM_SESSION_TRACE__{name.upper()}", value)
    else:
        (home / ".memtomem" / "config.d").mkdir()
        fragment = home / ".memtomem" / "config.d" / "trace.json"
        fragment.write_text(json.dumps({"session_trace": values}), encoding="utf-8")
    result = CliRunner().invoke(cli, ["config", "unset", *(f"session_trace.{n}" for n in values)])
    assert not shown(result.output)
    assert ENDPOINT in result.output
    assert result.output.count("nothing to remove") == 3


@pytest.mark.parametrize(
    ("name", "masked"),
    [
        ("langfuse_host", ENDPOINT),
        ("langfuse_public_key", "***"),
        ("langfuse_secret_key", "***"),
    ],
)
def test_config_set_refuses_a_value_as_it_is_shown(home: Path, name: str, masked: str) -> None:
    path = home / ".memtomem" / "config.json"
    before = path.read_bytes()
    result = CliRunner().invoke(cli, ["config", "set", f"session_trace.{name}", masked])
    assert result.exit_code != 0
    assert "hidden part" in result.output
    assert path.read_bytes() == before


def test_init_does_not_show_a_name_inside_a_url_setting(home: Path) -> None:
    path = home / ".memtomem" / "config.json"
    path.write_text(json.dumps({"webhook": {"url": {_url("hookmark"): True}}}), encoding="utf-8")
    argv = ["init", "--non-interactive", "--provider", "none", "--mcp", "skip"]
    output = _mm(*argv, "--memory-dir", str(home / "notes"))
    assert not shown(output)
    assert "webhook.url = ***" in output


@pytest.mark.parametrize("options", [[], ["--fresh"]])
def test_init(home: Path, options: list[str]) -> None:
    notes = str(home / "notes")
    argv = ["--non-interactive", "--provider", "none", "--mcp", "skip", "--memory-dir", notes]
    output = _mm("init", *options, *argv)
    assert not shown(output)
    if not options:
        assert f"webhook.url = {WEBHOOK}" in output
    # ``--fresh`` keeps these settings without a word, so there the file is what counts.
    saved = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
    assert saved["webhook"] == CONFIG["webhook"]
    assert saved["llm"]["base_url"] == CONFIG["llm"]["base_url"]


def test_init_masks_a_setting_whose_name_has_the_wrong_case(home: Path) -> None:
    path = home / ".memtomem" / "config.json"
    path.write_text(json.dumps({"webhook": {"URL": _url("hookmark")}}), encoding="utf-8")
    argv = ["init", "--non-interactive", "--provider", "none", "--mcp", "skip"]
    output = _mm(*argv, "--memory-dir", str(home / "notes"))
    assert not shown(output)
    assert f"webhook.URL = {WEBHOOK}" in output


async def test_mem_config(home: Path) -> None:
    from memtomem.runtime.components import close_components, create_components
    from memtomem.server.context import AppContext
    from memtomem.server.tools.status_config import mem_config

    components = await create_components()
    try:
        ctx = StubCtx(AppContext.from_components(components))
        everything = await mem_config(ctx=ctx)
        one = await mem_config(key="webhook.url", ctx=ctx)
        # MCP may not change these; the refusal must not repeat the value either.
        refused = await mem_config(key="session_trace.langfuse_host", value=_url("v2"), ctx=ctx)
        assert components.config.session_trace.langfuse_host == _url("v1")
    finally:
        await close_components(components)
    assert not shown(everything + one + refused)
    assert one == f"webhook.url = {WEBHOOK}"


async def test_web(home: Path) -> None:
    from memtomem.web.app import _lifespan, create_app

    app = create_app(lifespan=_lifespan, mode="dev")
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"X-Memtomem-CSRF": app.state.csrf_token},
        ) as client,
    ):
        for path in ("/api/config", "/api/config/defaults"):
            response = await client.get(path)
            assert response.status_code == 200
            assert not shown(response.text), path
        assert (await client.get("/api/config")).json()["embedding"]["base_url"] == ENDPOINT
        for name, value in CONFIG["session_trace"].items():
            response = await client.patch(
                "/api/config", json={"session_trace": {name: value + "2"}}
            )
            assert response.json()["applied"], response.text
            assert not shown(response.text)
        # What the page shows cannot replace what the file holds.
        path = home / ".memtomem" / "config.json"
        before = path.read_bytes()
        running = app.state.config.session_trace.model_dump()
        for name, masked in (
            ("langfuse_host", ENDPOINT),
            ("langfuse_public_key", "***"),
            ("langfuse_secret_key", "***"),
        ):
            response = await client.patch(
                "/api/config?persist=true", json={"session_trace": {name: masked}}
            )
            assert not response.json()["applied"], response.text
            assert "hidden part" in str(response.json()["rejected"]), response.text
            assert path.read_bytes() == before
            assert app.state.config.session_trace.model_dump() == running
        response = await client.patch("/api/config?persist=true", json={"mmr": {"enabled": True}})
        assert response.json()["applied"], response.text
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["mmr"]["enabled"] is True
    for section in ("embedding", "llm", "webhook"):
        assert saved[section] == CONFIG[section]
