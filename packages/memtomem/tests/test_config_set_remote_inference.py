"""``mm config set`` reports new remote inference and when MCP servers reload reranking."""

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
