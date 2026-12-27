"""``mm config set``/``unset`` report remote inference and when MCP servers reload reranking."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli import cli

from .helpers import set_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name)
    (tmp_path / ".memtomem").mkdir(parents=True)
    return tmp_path


def _write(home: Path, data: dict) -> None:
    data = {"indexing": {"auto_discover": False, **data.pop("indexing", {})}, **data}
    (home / ".memtomem" / "config.json").write_text(json.dumps(data), encoding="utf-8")


def _set(key: str, value: str) -> str:
    result = CliRunner().invoke(cli, ["config", "set", key, value])
    assert result.exit_code == 0, result.output
    return result.output


def _remote_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if line.startswith("Remote inference:")]


def test_disabling_cohere_warns_even_on_retry(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere", "enabled": True}})
    for _ in range(2):
        # The first write prunes the pin. Neither write tells us what a server is running.
        output = _set("rerank.enabled", "false")
        assert "keep their current rerank settings until you restart them" in output
        assert "send search queries and candidate text to Cohere" in output
        assert "Remote inference:" not in output


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("rerank.enabled", "true"),
        ("rerank.enabled", "false"),
        ("rerank.oversample", "3"),
        ("rerank.min_pool", "32"),
        ("rerank.max_pool", "250"),
    ],
)
def test_rerank_settings_explain_restart(home: Path, key: str, value: str) -> None:
    _write(home, {"rerank": {"provider": "fastembed"}})
    output = _set(key, value)
    assert "Running MCP servers" in output and "restart" in output
    assert "Cohere" not in output
    assert "Remote inference:" not in output


def test_rejected_rerank_set_skips_restart_note(home: Path) -> None:
    _write(home, {})
    result = CliRunner().invoke(cli, ["config", "set", "rerank.min_pool", "0"])
    assert result.exit_code == 1
    assert "Running MCP servers" not in result.output


_RESTART = "Running MCP servers keep their current rerank settings until you restart them."
_COHERE = "They may still send search queries and candidate text to Cohere."


def _unset(*keys: str, exit_code: int = 0) -> str:
    result = CliRunner().invoke(cli, ["config", "unset", *keys])
    assert result.exit_code == exit_code, result.output
    return result.output


def _saved(home: Path) -> dict:
    return json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))


def _fragment(home: Path, rerank: dict) -> None:
    (home / ".memtomem" / "config.d").mkdir()
    (home / ".memtomem" / "config.d" / "rerank.json").write_text(
        json.dumps({"rerank": rerank}), encoding="utf-8"
    )


@pytest.mark.parametrize("provider", ["cohere", "Cohere", "COHERE"])
def test_unset_and_set_print_the_same_note(home: Path, provider: str) -> None:
    """The reranker factory accepts the provider in any case."""
    data = {"rerank": {"provider": provider, "enabled": True}}
    _write(home, dict(data))
    set_note = _set("rerank.enabled", "false").splitlines()[-1]
    _write(home, dict(data))
    unset_note = _unset("rerank.enabled").splitlines()[-1]
    assert unset_note == set_note == f"{_RESTART} {_COHERE}"


@pytest.mark.parametrize(("key", "value"), [("rerank.enabled", "true"), ("rerank.min_pool", "32")])
def test_set_names_cohere_only_when_it_turns_reranking_off(
    home: Path, key: str, value: str
) -> None:
    _write(home, {"rerank": {"provider": "cohere"}})
    output = _set(key, value)
    assert _RESTART in output
    assert _COHERE not in output


def test_unset_prints_one_note_for_several_rerank_keys(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere", "enabled": True, "min_pool": 32}})
    output = _unset("rerank.enabled", "rerank.min_pool", "search.default_top_k")
    assert output.count(_RESTART) == 1
    assert output.count(_COHERE) == 1


@pytest.mark.parametrize(
    ("rerank", "key", "env"),
    [
        ({"provider": "fastembed", "enabled": True}, "rerank.enabled", {}),
        ({"provider": "cohere", "enabled": True, "min_pool": 32}, "rerank.min_pool", {}),
        ({"provider": "cohere", "min_pool": 32}, "rerank.min_pool", {}),
        ({"provider": "cohere", "enabled": False}, "rerank.enabled", {"ENABLED": "true"}),
        ({"provider": "cohere", "enabled": True}, "rerank.enabled", {"PROVIDER": "fastembed"}),
    ],
    ids=["local-provider", "other-key", "other-key-while-off", "still-on-by-env", "local-by-env"],
)
def test_unset_names_cohere_only_when_it_stops_cohere(
    home: Path, monkeypatch: pytest.MonkeyPatch, rerank: dict, key: str, env: dict
) -> None:
    _write(home, {"rerank": rerank})
    for name, value in env.items():
        monkeypatch.setenv(f"MEMTOMEM_RERANK__{name}", value)
    output = _unset(key)
    assert _RESTART in output
    assert "Cohere" not in output


def test_unset_reads_the_provider_from_the_environment(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(home, {"rerank": {"enabled": True}})
    monkeypatch.setenv("MEMTOMEM_RERANK__PROVIDER", "cohere")
    assert f"{_RESTART} {_COHERE}" in _unset("rerank.enabled")


def test_unset_reads_the_provider_from_a_fragment(home: Path) -> None:
    _write(home, {"rerank": {"enabled": True}})
    _fragment(home, {"provider": "cohere"})
    assert f"{_RESTART} {_COHERE}" in _unset("rerank.enabled")


def test_unset_does_not_name_cohere_when_a_fragment_keeps_it_on(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere", "enabled": False}})
    _fragment(home, {"enabled": True})
    output = _unset("rerank.enabled")
    assert _RESTART in output
    assert "Cohere" not in output


def test_unset_prints_the_note_when_the_file_is_removed(home: Path) -> None:
    path = home / ".memtomem" / "config.json"
    path.write_text('{"rerank": {"enabled": true}}', encoding="utf-8")
    _fragment(home, {"provider": "cohere"})
    assert f"{_RESTART} {_COHERE}" in _unset("rerank.enabled")
    assert not path.exists()


def test_unset_without_a_removed_rerank_key_prints_no_note(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere"}, "search": {"default_top_k": 12}})
    assert "Running MCP servers" not in _unset("rerank.enabled")
    assert "Running MCP servers" not in _unset("search.default_top_k")
    assert "Running MCP servers" not in _unset("rerank.enabledd", exit_code=1)


def test_unset_keeps_the_note_when_another_key_is_unknown(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere", "enabled": True}})
    assert f"{_RESTART} {_COHERE}" in _unset("rerank.enabled", "nope.nope", exit_code=1)


def test_unset_succeeds_when_the_config_cannot_be_loaded(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(home, {"rerank": {"provider": "cohere", "enabled": True}})

    def fail() -> None:
        raise ValueError("unreadable")

    monkeypatch.setattr("memtomem.cli.config_cmd._fresh_effective_config", fail)
    output = _unset("rerank.enabled")
    assert _RESTART in output
    assert "Cohere" not in output
    assert _saved(home) == {
        "indexing": {"auto_discover": False},
        "rerank": {"provider": "cohere"},
    }


def test_enabling_cohere_rerank_names_the_endpoint(home: Path) -> None:
    _write(home, {"rerank": {"provider": "cohere"}})
    output = _set("rerank.enabled", "true")
    assert "Running MCP servers" in output
    assert _remote_lines(output) == [
        "Remote inference: rerank provider cohere sends search queries and the text "
        "of candidate results to api.cohere.ai."
    ]


def test_rerank_already_enabled_by_env_is_not_new(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(home, {"rerank": {"provider": "cohere"}})
    monkeypatch.setenv("MEMTOMEM_RERANK__ENABLED", "true")
    assert "Remote inference:" not in _set("rerank.enabled", "true")


def test_shadowed_enable_keeps_override_and_restart_notes(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saved but outranked by the environment: nothing new is in effect."""
    _write(home, {"rerank": {"provider": "cohere"}})
    monkeypatch.setenv("MEMTOMEM_RERANK__ENABLED", "false")
    output = _set("rerank.enabled", "true")
    assert "Remote inference:" not in output
    assert "MEMTOMEM_RERANK__ENABLED" in output
    assert "Running MCP servers" in output


def test_auto_summarize_with_remote_llm_names_the_llm(home: Path) -> None:
    _write(home, {"llm": {"enabled": True, "provider": "anthropic"}})
    assert _remote_lines(_set("indexing.auto_summarize", "true")) == [
        "Remote inference: indexing.auto_summarize sends note text to llm provider "
        "anthropic at api.anthropic.com."
    ]


@pytest.mark.parametrize(
    "llm",
    [
        {"enabled": False, "provider": "anthropic"},
        {"enabled": True, "provider": "ollama"},
    ],
)
def test_auto_summarize_without_remote_llm_says_nothing(home: Path, llm: dict) -> None:
    _write(home, {"llm": llm})
    assert "Remote inference:" not in _set("indexing.auto_summarize", "true")


def test_disabling_auto_summarize_says_nothing(home: Path) -> None:
    _write(
        home,
        {
            "llm": {"enabled": True, "provider": "anthropic"},
            "indexing": {"auto_summarize": True},
        },
    )
    assert "Remote inference:" not in _set("indexing.auto_summarize", "false")


def test_unrelated_key_says_nothing_even_with_remote_config(home: Path) -> None:
    _write(home, {"embedding": {"provider": "openai", "model": "text-embedding-3-small"}})
    output = _set("search.default_top_k", "12")
    assert "Remote inference:" not in output
    assert "Running MCP servers" not in output


@pytest.mark.parametrize(
    "url",
    [
        pytest.param("http://[fe80::1%이더넷]/v1", id="zone"),
        pytest.param("https://h.example/" + "한" * 7400 + "/v1", id="over-long"),
    ],
)
def test_a_base_url_that_cannot_be_read_does_not_block_a_save(home: Path, url: str) -> None:
    _write(home, {"llm": {"enabled": True, "provider": "openai", "base_url": url}})
    assert "Remote inference:" not in _set("search.default_top_k", "12")
    saved = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
    assert saved["search"]["default_top_k"] == 12
    assert _remote_lines(_set("indexing.auto_summarize", "true")) == [
        "Remote inference: indexing.auto_summarize sends note text to llm provider "
        "openai at an unreadable URL."
    ]
