"""A diagnostic about a rejected setting does not show a credential (#4379).

The markers stand for credentials: the value of a setting that holds one, given in the
wrong type, or one inside a rejected structure. A rejected number or word is still
quoted, because that is what makes the message useful.
"""

from __future__ import annotations

import json
import logging
import traceback
import warnings
from pathlib import Path

import pytest
from click.testing import CliRunner
from pydantic import ValidationError

import memtomem.config as config_module
from helpers import set_home
from memtomem.cli import _bootstrap, cli
from memtomem.config import Mem2MemConfig, coerce_and_validate, validation_error_message
from memtomem.server.helpers import _set_config_key

MARK = "credentialmark"
_RULE = {"path_glob": 5, "namespace": "x", "api_key": MARK}

# The settings that hold a credential, or a URL that can hold one, and that the section
# validation refuses. In config.json the Langfuse ones are refused earlier, when they are
# converted, so they have their own test.
CREDENTIAL_SETTINGS = [
    ("embedding", "api_key"),
    ("embedding", "base_url"),
    ("rerank", "api_key"),
    ("llm", "api_key"),
    ("llm", "base_url"),
    ("webhook", "secret"),
    ("webhook", "url"),
    ("webhook", "proxy"),
]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    set_home(monkeypatch, tmp_path)
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", tmp_path / ".memtomem" / "config.json")
    (tmp_path / ".memtomem" / "config.d").mkdir(parents=True)
    return tmp_path


def _write(home: Path, layer: str, content: dict) -> None:
    name = "config.json" if layer == "config.json" else "config.d/10.json"
    (home / ".memtomem" / name).write_text(json.dumps(content), encoding="utf-8")


def _load(caplog: pytest.LogCaptureFixture, *, strict: bool = False) -> tuple[Mem2MemConfig, str]:
    """The loaded config, and everything the load reported."""
    caplog.clear()
    config = Mem2MemConfig()
    with warnings.catch_warnings(record=True) as shown, caplog.at_level(logging.DEBUG):
        warnings.simplefilter("always")
        config_module.load_config_d(config)
        config_module.load_config_overrides(config, migrate=False, strict=strict)
    stored = [str(entry) for entry in config.load_diagnostics]
    return config, "\n".join([caplog.text, *(str(w.message) for w in shown), *stored])


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
@pytest.mark.parametrize("wrong", [[MARK], {"k": MARK}], ids=["list", "object"])
@pytest.mark.parametrize(("section", "name"), CREDENTIAL_SETTINGS)
def test_a_credential_of_the_wrong_type(home, caplog, section, name, wrong, layer) -> None:
    _write(home, layer, {section: {name: wrong}})
    config, reported = _load(caplog)
    assert MARK not in reported
    assert [(e.section, e.layer) for e in config.load_diagnostics] == [(section, layer)]
    # The serializer warning was the only text that named the field.
    assert f"{name}: Input should be a valid string" in config.load_diagnostics[0].error


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
@pytest.mark.parametrize("wrong", [[MARK], {"k": MARK}], ids=["list", "object"])
@pytest.mark.parametrize("name", ["langfuse_secret_key", "langfuse_host"])
def test_a_langfuse_credential_of_the_wrong_type(home, caplog, name, wrong, layer) -> None:
    _write(home, layer, {"session_trace": {name: wrong}})
    config, reported = _load(caplog)
    assert name in reported
    assert MARK not in reported + str(getattr(config.session_trace, name))


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
def test_a_credential_inside_a_rejected_entry(home, caplog, layer) -> None:
    _write(home, layer, {"namespace": {"rules": [_RULE]}})
    _config, reported = _load(caplog)
    assert "namespace.rules" in reported
    assert "path_glob" in reported
    assert MARK not in reported


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
def test_a_credential_in_a_structure_a_validator_refuses(home, caplog, layer) -> None:
    _write(home, layer, {"search": {"rrf_weights": {"k": MARK}}})
    _config, reported = _load(caplog)
    assert "search.rrf_weights" in reported
    assert MARK not in reported


@pytest.mark.parametrize("value", [[MARK], {"k": MARK}], ids=["list", "object"])
@pytest.mark.parametrize("expected", [bool, int, float])
def test_a_structure_where_a_scalar_belongs_is_named_by_its_type(value, expected) -> None:
    with pytest.raises(ValueError) as refused:
        coerce_and_validate(value, {"type": expected})
    assert str(refused.value) == f"cannot convert {type(value).__name__} to {expected.__name__}"


@pytest.mark.parametrize(
    ("section", "name", "value"),
    [
        ("indexing", "summary_language", {"api_key": MARK}),
        ("indexing", "exclude_patterns", [{"api_key": MARK}, {"api_key": MARK}]),
        ("session_trace", "langfuse_host", [MARK]),
    ],
)
def test_a_structure_is_not_turned_into_text(home, caplog, section, name, value) -> None:
    """As text it would be accepted, and shown as an ordinary setting."""
    _write(home, "config.json", {section: {name: value}})
    config, reported = _load(caplog)
    assert f"{section}.{name}" in reported
    assert MARK not in reported + str(getattr(getattr(config, section), name))


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ({"md": False, "py": True}, "expected a list of extensions, got dict"),
        ([{"md": False}], "extension must be a string, got dict"),
    ],
)
def test_an_object_for_the_extensions_is_refused_in_a_fragment(
    home, caplog, value, problem
) -> None:
    """The field reads any iterable: an object turned on every extension it names."""
    before = Mem2MemConfig().indexing
    _write(home, "config.d", {"indexing": {"supported_extensions": value, "max_chunk_tokens": 777}})
    config, _reported = _load(caplog)
    [entry] = config.load_diagnostics
    assert (entry.section, entry.layer) == ("indexing", "config.d")
    assert entry.error == f"supported_extensions: {problem}"
    # The whole section is dropped: a part of it could index files nobody chose.
    assert config.indexing == before


def test_the_mcp_reply_does_not_repeat_a_rejected_list() -> None:
    reply = _set_config_key(Mem2MemConfig(), "namespace.rules", json.dumps([_RULE]))
    assert reply.startswith("Invalid value for 'namespace.rules': item[0]: path_glob: ")
    assert MARK not in reply


@pytest.mark.parametrize("value", [{"token": MARK}, [MARK]], ids=["object", "list"])
def test_init_names_the_type_of_a_structure_it_refuses(home, value) -> None:
    _write(home, "config.json", {"embedding": {"threads": value}})
    result = CliRunner().invoke(
        cli, ["init", "--non-interactive", "--provider", "none", "--mcp", "skip"]
    )
    assert result.exit_code == 1, result.output
    assert f"    - embedding.threads = {type(value).__name__}" in result.output.splitlines()
    assert "threads: Input should be a valid integer" in result.output
    assert "(threads)" not in result.output  # the field is named once
    assert MARK not in result.output


@pytest.mark.parametrize(
    ("name", "value", "problem"),
    [
        ("default_top_k", -5, "must be >= 1, got -5"),
        ("tokenizer", "bogus", "got 'bogus'"),
    ],
)
def test_a_number_or_word_out_of_range_is_still_quoted(home, caplog, name, value, problem) -> None:
    _write(home, "config.json", {"search": {name: value}})
    _config, reported = _load(caplog)
    assert f"Invalid config value for search.{name}" in reported
    assert problem in reported


def test_a_rejected_word_is_still_quoted(home, caplog) -> None:
    _write(home, "config.json", {"search": {"default_top_k": "seven"}})
    _config, reported = _load(caplog)
    assert "Invalid config value for search.default_top_k" in reported
    assert "cannot convert 'seven' to int" in reported


@pytest.mark.parametrize("command", [["config", "show"], ["status"], ["mem", "migrate-headers"]])
def test_an_environment_variable_of_the_wrong_type(home, monkeypatch, command) -> None:
    _write(home, "config.json", {})
    monkeypatch.setenv("MEMTOMEM_LLM", json.dumps({"api_key": [MARK]}))
    result = CliRunner().invoke(cli, command)
    assert result.exit_code != 0
    printed = result.output + "".join(traceback.format_exception(result.exception))
    assert "api_key" in printed
    assert MARK not in printed


def test_an_error_formatted_with_its_cause(home, caplog) -> None:
    """What ``exc_info=True`` writes when a strict load refuses the file."""
    _write(home, "config.json", {"webhook": {"secret": [MARK]}})
    with pytest.raises(Exception) as refused:
        _load(caplog, strict=True)
    assert isinstance(refused.value.__cause__, ValidationError)
    formatted = "".join(traceback.format_exception(refused.value))
    assert "webhook" in formatted
    assert MARK not in formatted


def test_field_names_are_added_only_when_asked() -> None:
    with pytest.raises(ValidationError) as refused:
        config_module.WebhookConfig.model_validate({"secret": [MARK]})
    assert validation_error_message(refused.value) == "Input should be a valid string"
    assert validation_error_message(refused.value, fields=True) == (
        "secret: Input should be a valid string"
    )
