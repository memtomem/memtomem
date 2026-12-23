"""#2411: display escaping must not change the values next to the display."""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import click
import pytest
from click.testing import CliRunner

from memtomem import config as cfg_mod
from memtomem._runtime_paths import _hint_quote, scrub_text
from memtomem.cli import _index_progress, cli, config_cmd, init_cmd
from memtomem.config import EmbeddingConfig, Mem2MemConfig, StorageConfig
from memtomem.errors import ConfigError, ConfigFragmentError
from memtomem.server.tools import status_config
from memtomem.storage.sqlite_backend import SqliteBackend

from helpers import set_home


HOSTILE = "name\nFORGED\r\x1b[2J\x07"
ESCAPED = r"name\x0aFORGED\x0d\x1b[2J\x07"


@pytest.fixture
def config_home(tmp_path, monkeypatch):
    set_home(monkeypatch, tmp_path)
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name, raising=False)
    root = tmp_path / ".memtomem"
    root.mkdir()
    return root


@pytest.mark.parametrize("value", [HOSTILE, "한국어 모델", "name\x85\u2028end", "name\ud800end"])
async def test_mcp_text_escapes_without_changing_config_or_store(config_home, monkeypatch, value):
    config = Mem2MemConfig()
    config.embedding.provider = value
    config.embedding.model = value
    stored = {"provider": value, "model": value, "dimension": 384}
    mismatch = {"stored": stored, "configured": dict(stored)}
    storage = SimpleNamespace(
        stored_embedding_info=stored,
        embedding_mismatch=mismatch,
        get_stats=AsyncMock(return_value={"total_chunks": 0, "total_sources": 0}),
        get_all_source_files=AsyncMock(return_value=[]),
        fts_tokenizer=config.search.tokenizer,
        fts_tokenizer_effective=config.search.tokenizer,
    )
    app = SimpleNamespace(config=config, storage=storage)
    monkeypatch.setattr(status_config, "_get_app_initialized", AsyncMock(return_value=app))
    monkeypatch.setattr(status_config, "_collect_concurrent_writers", lambda path: None)
    monkeypatch.setattr(
        "memtomem.server.tools.search._resolve_project_context_root", lambda app: None
    )
    before = copy.deepcopy(mismatch)
    shown = ESCAPED if value == HOSTILE else scrub_text(value)
    assert shown and shown.isprintable()

    stats = await status_config.mem_stats()
    assert stats.splitlines()[-1] == (
        f"- Embedding: DEGRADED — stored {shown}/{shown} (384d) "
        f"vs configured {shown}/{shown} (384d). "
        'Run mem_embedding_reset(mode="apply_current") to repair.'
    )
    reset = await status_config.mem_embedding_reset(mode="status")
    assert reset.splitlines()[1] == f"  DB stored:  {shown}/{shown} (384d)"
    assert reset.splitlines()[2] == f"  Config:     {shown}/{shown} (0d)"
    assert await status_config.mem_config(key="embedding.model") == f"embedding.model = {shown}"
    assert json.loads(await status_config.mem_config())["embedding"]["model"] == value
    assert config.embedding.model == value
    report = await status_config.collect_status_report(app)
    warning = next(w for w in report["warnings"] if w["kind"] == "embedding_dim_mismatch")
    assert warning["stored"] == before["stored"]
    assert warning["configured"] == before["configured"]
    assert report["config"]["embedding"]["model"] == value
    assert storage.embedding_mismatch == before
    assert storage.stored_embedding_info == before["stored"]


@pytest.mark.parametrize("color", [False, True])
@pytest.mark.parametrize("value", [HOSTILE, "한국어 모델", "name\x85\u2028end", "name\ud800end"])
def test_cli_table_and_json_keep_separate_contracts(config_home, value, color):
    path = config_home / "config.json"
    # Disable the existing legacy migration so this pin measures display only.
    path.write_text(
        json.dumps(
            {
                "embedding": {"model": value, "api_key": HOSTILE},
                "indexing": {"auto_discover": False},
            }
        )
    )
    before = path.read_bytes()
    runner = CliRunner()
    result = runner.invoke(cli, ["config", "show"], color=color)
    assert result.exit_code == 0, repr(result.output)
    shown = ESCAPED if value == HOSTILE else scrub_text(value)
    assert f"  model = {shown}" in click.unstyle(result.stdout).splitlines()
    assert "  api_key = ***" in click.unstyle(result.stdout).splitlines()
    for flag in (["--json"], ["--format", "json"]):
        result = runner.invoke(cli, ["config", "show", *flag])
        assert result.exit_code == 0, repr(result.output)
        data = json.loads(result.stdout)
        assert data["embedding"]["model"] == value
        assert data["embedding"]["api_key"] == "***"
    assert path.read_bytes() == before


def test_cli_set_escapes_both_values_but_persists_original(config_home):
    path = config_home / "config.json"
    path.write_text(json.dumps({"namespace": {"default_namespace": HOSTILE}}))
    new = HOSTILE + "-new"
    result = CliRunner().invoke(
        cli, ["config", "set", "namespace.default_namespace", new], color=True
    )
    assert result.exit_code == 0, repr(result.output)
    assert click.unstyle(result.stdout).splitlines()[0] == (
        f"namespace.default_namespace: {ESCAPED} -> {ESCAPED}-new"
    )
    assert json.loads(path.read_text())["namespace"]["default_namespace"] == new
    loaded = Mem2MemConfig()
    cfg_mod.load_config_overrides(loaded, migrate=False)
    assert loaded.namespace.default_namespace == new


def test_cli_effective_warning_and_unset_escape_shared_value(config_home, monkeypatch):
    monkeypatch.setenv("MEMTOMEM_NAMESPACE__DEFAULT_NAMESPACE", HOSTILE)
    runner = CliRunner()
    result = runner.invoke(cli, ["config", "set", "namespace.default_namespace", "new"], color=True)
    assert result.exit_code == 0, repr(result.output)
    text = click.unstyle(result.stdout)
    assert f"effective value is still {ESCAPED}." in text
    assert HOSTILE not in text
    result = runner.invoke(cli, ["config", "unset", "namespace.default_namespace"], color=True)
    assert result.exit_code == 0, repr(result.output)
    # Repeat the no-pin case: it reports the effective environment value.
    result = runner.invoke(cli, ["config", "unset", "namespace.default_namespace"], color=True)
    assert result.exit_code == 0, repr(result.output)
    assert f"supplies {ESCAPED}" in click.unstyle(result.stdout)
    assert HOSTILE not in result.stdout
    assert os.environ["MEMTOMEM_NAMESPACE__DEFAULT_NAMESPACE"] == HOSTILE


def test_cli_set_masks_secret_before_escaping(config_home, monkeypatch):
    path = config_home / "config.json"
    path.write_text(json.dumps({"session_trace": {"langfuse_secret_key": HOSTILE}}))
    monkeypatch.setenv("MEMTOMEM_SESSION_TRACE__LANGFUSE_SECRET_KEY", HOSTILE + "-env")
    result = CliRunner().invoke(
        cli, ["config", "set", "session_trace.langfuse_secret_key", HOSTILE + "-new"], color=True
    )
    assert result.exit_code == 0, repr(result.output)
    assert "session_trace.langfuse_secret_key: *** -> ***" in result.stdout
    assert "effective value is still ***." in result.stdout
    assert "FORGED" not in result.stdout
    assert json.loads(path.read_text())["session_trace"]["langfuse_secret_key"] == HOSTILE + "-new"


@pytest.mark.parametrize("body", ["{bad", "[]", '{"search": {"rrf_k": 0}}'])
def test_fragment_log_escapes_message_and_retains_exact_path(config_home, caplog, body):
    if os.name == "nt":
        pytest.skip("Windows filenames cannot contain newline or ESC; virtual-path pin covers it")
    directory = config_home / "config.d"
    directory.mkdir()
    path = directory / f"{HOSTILE}.json"
    path.write_text(body)
    config = Mem2MemConfig()
    with caplog.at_level(logging.WARNING, logger="memtomem.config"):
        cfg_mod.load_config_d(config)
    records = [r for r in caplog.records if r.name == "memtomem.config"]
    assert len(records) == 1
    record = records[0]
    assert str(directory / f"{ESCAPED}.json") in record.getMessage()
    assert record.getMessage().isprintable()
    assert record.config_fragment_path == str(path)
    assert json.loads(json.dumps({"path": record.config_fragment_path}))["path"] == str(path)
    assert path.read_text() == body
    if config.load_diagnostics:
        assert config.load_diagnostics[0].path == str(path)
    caplog.clear()
    cfg_mod.load_config_d(config, quiet=True)
    assert not caplog.records
    with pytest.raises(ConfigFragmentError) as exc:
        cfg_mod.load_config_d(config, quiet=True, strict=True)
    assert str(path) in str(exc.value)
    assert not caplog.records


def test_fragment_log_virtual_path_on_all_platforms(config_home, monkeypatch, caplog):
    path = config_home / f"{HOSTILE}\x85\ud800.json"

    # A virtual directory exercises impossible filenames on Windows too.
    class VirtualFragment:
        suffix = ".json"

        def is_file(self):
            return True

        def read_text(self, **kwargs):
            return "[]"

        def __str__(self):
            return str(path)

    directory = SimpleNamespace(is_dir=lambda: True, iterdir=lambda: [VirtualFragment()])
    monkeypatch.setattr(cfg_mod, "_config_d_path", lambda: directory)
    with caplog.at_level(logging.WARNING, logger="memtomem.config"):
        cfg_mod.load_config_d(Mem2MemConfig())
    record = next(r for r in caplog.records if r.name == "memtomem.config")
    assert (
        record.getMessage()
        == f"Config fragment {scrub_text(str(path))} is not a JSON object (ignored)"
    )
    assert record.config_fragment_path == str(path)


@pytest.mark.parametrize(
    "document",
    [
        {"indexing": {"max_chunk_tokens": HOSTILE}},
        {HOSTILE: {"key": "value"}},
    ],
    ids=["rejected-value", "unknown-section"],
)
def test_override_log_escapes_text_from_the_file(config_home, caplog, document):
    path = config_home / "config.json"
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    with caplog.at_level(logging.WARNING, logger="memtomem.config"):
        cfg_mod.load_config_overrides(Mem2MemConfig(), migrate=False)
    messages = [r.getMessage() for r in caplog.records if r.name == "memtomem.config"]
    assert any("FORGED" in message for message in messages)
    assert all(message.isprintable() for message in messages)
    assert path.read_bytes() == before


@pytest.mark.parametrize("fresh", [True, False], ids=["reset-block", "preserved-block"])
def test_init_blocks_escape_values_from_the_file(config_home, fresh):
    path = config_home / "config.json"
    path.write_text(json.dumps({"indexing": {"chunk_input_prefix": HOSTILE}}))
    args = ["init", "--non-interactive", "--preset", "minimal", "--mcp", "skip"]
    result = CliRunner().invoke(cli, [*args, "--fresh"] if fresh else args, color=True)
    assert result.exit_code == 0, repr(result.output)
    lines = click.unstyle(result.output).splitlines()
    marker = "[-]" if fresh else "[!]"
    shown = [line for line in lines if f"{marker} indexing.chunk_input_prefix" in line]
    assert len(shown) == 1
    assert ESCAPED in shown[0]
    assert HOSTILE not in result.output
    assert not any(line.startswith("FORGED") for line in lines)


_INIT_ARGS = ["init", "--non-interactive", "--preset", "minimal", "--mcp", "skip"]


@pytest.mark.parametrize("fresh", [True, False], ids=["fresh", "plain"])
def test_init_never_prints_a_credential_from_the_file(config_home, fresh):
    secrets = {
        "llm": {"api_key": "canary-llm"},
        "webhook": {"secret": "canary-webhook"},
        "session_trace": {"langfuse_secret_key": "canary-langfuse"},
    }
    path = config_home / "config.json"
    path.write_text(json.dumps(secrets))
    result = CliRunner().invoke(cli, [*_INIT_ARGS, "--fresh"] if fresh else _INIT_ARGS)
    assert result.exit_code == 0, repr(result.output)
    assert "canary" not in result.output
    if not fresh:
        for key in ("llm.api_key", "webhook.secret", "session_trace.langfuse_secret_key"):
            assert f"[!] {key} = ***   (built-in default: )" in result.output
    saved = json.loads(path.read_text())
    for section, values in secrets.items():
        for key, value in values.items():
            assert saved[section][key] == value


def test_init_reset_block_masks_a_credential(capsys):
    init_cmd._emit_reset_block([("section.other_secret_key", "canary", "")], None)
    out = capsys.readouterr().out
    assert "[-] section.other_secret_key: *** →  (default)" in out
    assert "canary" not in out


def test_init_shows_list_values_readably_and_escaped():
    assert init_cmd._fmt_config_value(["~/메모"]) == '["~/메모"]'
    shown = init_cmd._fmt_config_value([HOSTILE + "\x7f\u2028\u202e"])
    assert shown.isprintable()
    assert "FORGED" in shown


def test_init_remote_endpoint_list_escapes_the_provider(config_home):
    path = config_home / "config.json"
    path.write_text(json.dumps({"llm": {"enabled": True, "provider": HOSTILE}}))
    result = CliRunner().invoke(cli, _INIT_ARGS, color=True)
    assert result.exit_code == 0, repr(result.output)
    # The classifier lower-cases the provider id.
    assert f"- llm ({scrub_text(HOSTILE.lower())}) -> " in click.unstyle(result.output)
    assert HOSTILE.lower() not in result.output


def test_init_skipped_reset_notice_escapes_the_detail(capsys):
    init_cmd._warn_embedding_reset_skipped(
        {"provider": "onnx", "model": "m", "dimension": 384},
        init_cmd._EmbeddingResetTarget(reason="reason", detail=f"in effect: {HOSTILE}"),
    )
    out = capsys.readouterr().out
    assert f"    Detail:       in effect: {ESCAPED}\n" in out
    assert HOSTILE not in out


async def test_init_embedding_mismatch_escapes_both_identities(tmp_path, monkeypatch, capsys):
    stored = {
        "provider": HOSTILE,
        "model": "old",
        "dimension": 3,
        "policy_fingerprint": None,
        "max_sequence_tokens": None,
    }
    storage = SimpleNamespace(
        initialize=AsyncMock(),
        close=AsyncMock(),
        embedding_mismatch={"stored": stored},
        stored_embedding_info=stored,
    )
    monkeypatch.setattr(
        "memtomem.storage.sqlite_backend.SqliteBackend", lambda *args, **kwargs: storage
    )
    monkeypatch.setattr(
        "memtomem.embedding.identity.embedding_reset_counts", AsyncMock(return_value=(None, None))
    )
    embedding = EmbeddingConfig(provider="ollama", model=HOSTILE, dimension=4)
    monkeypatch.setattr(
        init_cmd,
        "_embedding_reset_target",
        lambda state: init_cmd._EmbeddingResetTarget(embedding=embedding),
    )
    await init_cmd._check_embedding_mismatch(
        {"db_path": str(tmp_path / "db"), "profile": None}, interactive=False
    )
    out = click.unstyle(capsys.readouterr().out)
    assert f"    DB stored:  {ESCAPED}/old (3d)\n" in out
    assert f"    New config: ollama/{ESCAPED} (4d)\n" in out
    assert HOSTILE not in out


@pytest.mark.parametrize("key", ["custom.api_key.prod", "custom.secret.hmac", "llm.api_key"])
def test_init_masks_a_value_stored_under_a_secret_name(key):
    assert init_cmd._fmt_config_setting(key, "canary") == "***"
    # The defaults column stays readable: there is nothing to hide.
    assert init_cmd._fmt_config_setting(key, "") == ""
    assert init_cmd._fmt_config_setting(key, None) == "null"


def test_init_rules_banner_escapes_the_glob(capsys):
    rule = {"path_glob": HOSTILE, "namespace": "legacy"}
    init_cmd._emit_rules_banner([("c", rule)], [("c", rule)], [("c", rule)], [("c", rule)])
    lines = capsys.readouterr().out.splitlines()
    assert sum(ESCAPED in line for line in lines) == 4
    assert not any(line.startswith("FORGED") for line in lines)


@pytest.mark.parametrize("env", ["MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH"])
def test_init_download_hint_escapes_the_cache_directory(monkeypatch, env):
    monkeypatch.delenv("MEMTOMEM_FASTEMBED_CACHE", raising=False)
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    monkeypatch.setenv(env, HOSTILE)
    assert init_cmd._fastembed_cache_hint() == f"{ESCAPED}, from ${env}"


def test_init_index_command_quotes_only_when_needed():
    arg = init_cmd._index_path_arg
    for plain in ("~/memories", "/srv/notes-1/a_b.d", "/srv/메모"):
        assert arg(plain) == plain
    # ``~`` would not expand inside the quotes.
    assert arg("~/my notes") == _hint_quote(Path("~/my notes").expanduser())
    assert arg("/srv/my notes") == _hint_quote(Path("/srv/my notes"))
    assert arg("/srv/a;b") == _hint_quote(Path("/srv/a;b"))
    assert arg("-notes") == "-- -notes"
    assert arg(f"/srv/{HOSTILE}").isprintable()


@pytest.mark.parametrize("retryable", [True, False])
def test_init_seed_failure_escapes_the_error_and_quotes_the_path(
    tmp_path, monkeypatch, capsys, retryable
):
    from memtomem.errors import NamespaceResolutionError

    async def fail(*args, **kwargs):
        raise (NamespaceResolutionError if retryable else RuntimeError)(HOSTILE)

    monkeypatch.setattr(init_cmd, "_run_index_with_progress", fail)
    notes = tmp_path / "my notes"
    assert init_cmd._seed_with_progress([notes]) is False
    out = capsys.readouterr().out
    assert ESCAPED in out
    assert HOSTILE not in out
    assert f"mm index {_hint_quote(notes)}" in out


def test_index_reports_escape_paths_and_errors(capsys):
    _index_progress.print_blocked_summary(
        blocked=1, blocked_paths=[HOSTILE], blocked_project_shared=0, bypass_hint="hint"
    )
    _index_progress.print_exempted_summary(exempted=1, exempted_paths=[HOSTILE])
    _index_progress.print_index_errors(
        [HOSTILE, f"later {HOSTILE}"], retryable_errors=[HOSTILE], retry_hint="hint"
    )
    out = capsys.readouterr().out
    assert out.count(ESCAPED) == 4
    assert HOSTILE not in out
    # Matching a retryable error still uses the original text.
    assert f"ERROR (retryable): {ESCAPED}" in out


def test_init_reset_check_failure_escapes_the_error(tmp_path, monkeypatch, capsys):
    async def fail(*args, **kwargs):
        raise OSError(HOSTILE)

    monkeypatch.setattr(init_cmd, "_check_embedding_mismatch", fail)
    db = tmp_path / "memtomem.db"
    db.touch()
    init_cmd._maybe_offer_embedding_reset({"db_path": str(db)}, interactive=False)
    out = capsys.readouterr().out
    assert f"(OSError: {ESCAPED})" in out
    assert HOSTILE not in out


def test_keyword_index_rebuild_failure_escapes_the_error(monkeypatch, capsys):
    storage = SimpleNamespace(
        set_fts_tokenizer=lambda name: None,
        initialize=AsyncMock(side_effect=OSError(HOSTILE)),
        close=AsyncMock(),
    )
    monkeypatch.setattr("memtomem.storage.factory.create_storage", lambda *a, **k: storage)
    with pytest.raises(SystemExit):
        config_cmd._rebuild_fts(Mem2MemConfig(), requested="unicode61", effective="unicode61")
    out = capsys.readouterr().out
    assert f"rebuild failed: {ESCAPED}" in out
    assert HOSTILE not in out


def test_init_reports_a_refused_config_without_raw_text(config_home, monkeypatch):
    def refuse(**kwargs):
        raise ConfigError(f"Invalid config section in {HOSTILE}")

    monkeypatch.setattr("memtomem.config_signature.build_fresh_config", refuse)
    with pytest.raises(click.ClickException) as exc:
        init_cmd._emit_remote_inference_summary(config_home / "config.json", to_stderr=False)
    assert exc.value.message == f"Invalid config section in {ESCAPED}"


async def test_stored_model_warning_escapes_the_database_text(tmp_path, caplog):
    config = StorageConfig(sqlite_path=tmp_path / "memtomem.db")
    first = SqliteBackend(config, dimension=8, embedding_provider="ollama", embedding_model=HOSTILE)
    await first.initialize()
    await first.close()
    second = SqliteBackend(config, dimension=8, embedding_provider="ollama", embedding_model="new")
    with caplog.at_level(logging.WARNING):
        await second.initialize()
    try:
        messages = [r.getMessage() for r in caplog.records if "Stored embedding model" in r.msg]
        assert messages and all(f"ollama/{ESCAPED} " in m and m.isprintable() for m in messages)
        # Only the message is escaped: the mismatch keeps the stored name.
        assert second.embedding_mismatch["stored"]["model"] == HOSTILE
    finally:
        await second.close()


def test_init_summary_escapes_the_home_directory(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("Windows filenames cannot contain newline or ESC")
    for name in list(os.environ):
        if name.upper().startswith("MEMTOMEM_"):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / HOSTILE
    home.mkdir()
    set_home(monkeypatch, home)
    result = CliRunner().invoke(cli, _INIT_ARGS, color=True)
    assert result.exit_code == 0, repr(result.output)
    config_path = scrub_text(str(home / ".memtomem" / "config.json"))
    assert f"  Config: {config_path}" in result.output
    assert f"  Config:     {config_path}" in result.output
    assert HOSTILE not in result.output
