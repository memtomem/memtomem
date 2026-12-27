"""Tests for ``mm embedding-reset --yes`` (issue #2065).

``--mode apply-current`` is destructive and was the last confirmation
prompt with no non-interactive escape, so cron/CI had to reach for
``yes | mm …`` — which dies with SIGPIPE under ``set -o pipefail``.  The
contract here is the flag's *shape*, not the wipe itself
(``reset_embedding_meta`` is covered in the storage tests):

* ``--mode apply-current --yes`` never reads stdin — proven by running it
  with no input at all, which makes ``click.confirm`` abort (exit 1) if
  the prompt is still reached;
* without ``--yes`` the prompt survives, and answering ``n`` cancels;
* ``--yes`` outside ``apply-current`` is a ``UsageError``, mirroring
  ``mm gc``'s "``--yes`` requires ``--apply``".
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli

from .helpers import make_chunk, set_home


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Tmp HOME + stripped ``MEMTOMEM_*`` env, with the module-bound
    ``_bootstrap._CONFIG_PATH`` repointed (a bare ``HOME`` override leaves
    the real ``~/.memtomem/config.json`` in play — #2103)."""
    from memtomem.cli import _bootstrap

    for var in [k for k in os.environ if k.startswith("MEMTOMEM_")]:
        monkeypatch.delenv(var, raising=False)

    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.chdir(h)
    set_home(monkeypatch, h)
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", h / ".memtomem" / "config.json")
    return h


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def _install(home, runner: CliRunner) -> None:
    mem_dir = home / "memories"
    mem_dir.mkdir(exist_ok=True)
    (mem_dir / "note.md").write_text("# memo\n\nhello embedding reset\n", encoding="utf-8")
    result = runner.invoke(
        cli,
        [
            "init",
            "--non-interactive",
            "--provider",
            "none",
            "--memory-dir",
            str(mem_dir),
            "--mcp",
            "skip",
        ],
    )
    assert result.exit_code == 0, f"init failed: {result.output}"


def test_apply_current_with_yes_does_not_prompt(home, runner: CliRunner) -> None:
    _install(home, runner)

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"], input="")

    # Empty stdin is the discriminator: a surviving ``click.confirm`` gets
    # EOF and aborts with exit 1, so exit 0 can only mean it was skipped.
    assert result.exit_code == 0, result.output
    assert "DB reset to" in result.output
    assert "Continue?" not in result.output


def test_short_flag_is_accepted(home, runner: CliRunner) -> None:
    _install(home, runner)

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "-y"], input="")

    assert result.exit_code == 0, result.output
    assert "DB reset to" in result.output


def test_apply_current_without_yes_still_prompts(home, runner: CliRunner) -> None:
    _install(home, runner)

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "Continue?" in result.output
    assert "Cancelled." in result.output
    assert "DB reset to" not in result.output


@pytest.mark.parametrize("mode", ["status", "revert-to-stored"])
def test_yes_outside_apply_current_is_a_usage_error(home, runner: CliRunner, mode: str) -> None:
    _install(home, runner)

    result = runner.invoke(cli, ["embedding-reset", "--mode", mode, "--yes"], input="")

    assert result.exit_code == 2, result.output
    assert "--yes requires --mode apply-current" in result.stderr


def test_bare_yes_does_not_silently_run_status(home, runner: CliRunner) -> None:
    """``--mode`` defaults to ``status``, so a bare ``--yes`` must refuse
    rather than print status — the exact "reset without asking" misread the
    flag exists to remove."""
    _install(home, runner)

    result = runner.invoke(cli, ["embedding-reset", "--yes"], input="")

    assert result.exit_code == 2, result.output
    assert "Embedding Status" not in result.output


def test_help_documents_the_non_interactive_form(runner: CliRunner) -> None:
    result = runner.invoke(cli, ["embedding-reset", "--help"])

    assert result.exit_code == 0
    assert "--yes" in result.output
    assert "-y" in result.output


def test_help_describes_guidance_and_storage_initialization(runner: CliRunner) -> None:
    result = runner.invoke(cli, ["embedding-reset", "--help"])

    assert result.exit_code == 0
    output = " ".join(result.output.split())
    assert "Show stored settings and recovery instructions" in output
    assert "do not write config.json" in output
    assert "may create or initialize the database" in output
    assert "Switch runtime embedder" not in output


@pytest.mark.parametrize("scenario", ["model", "policy", "none"])
def test_revert_guidance_preserves_mismatch_config_and_data(home, runner, scenario) -> None:
    from memtomem.config import EmbeddingConfig, StorageConfig, embedding_policy_fingerprint
    from memtomem.storage.sqlite_backend import SqliteBackend

    stored = EmbeddingConfig(
        provider="onnx", model="bge-small-en-v1.5", dimension=384, max_sequence_tokens=1024
    )
    configured = stored.model_copy(deep=True)
    if scenario == "model":
        configured = EmbeddingConfig(provider="none", model="", dimension=0)
    elif scenario == "policy":
        configured.max_sequence_tokens = 128
    else:
        stored = EmbeddingConfig(provider="none", model="", dimension=0)

    config_path = home / ".memtomem" / "config.json"
    config_path.parent.mkdir()
    # Deliberately legacy: an accidental migration would change bytes and mtime.
    config_path.write_text(json.dumps({"embedding": configured.model_dump()}), encoding="utf-8")
    config_before = config_path.read_bytes()
    mtime_before = config_path.stat().st_mtime_ns
    db_path = config_path.with_name("memtomem.db")
    vector = [1.0] + [0.0] * (stored.dimension - 1) if stored.dimension else []

    def backend(embedding):
        return SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=embedding.dimension,
            embedding_provider=embedding.provider,
            embedding_model=embedding.model,
            embedding_policy_fingerprint=embedding_policy_fingerprint(embedding),
            embedding_max_sequence_tokens=embedding.max_sequence_tokens,
            strict_dim_check=False,
        )

    async def seed():
        storage = backend(stored)
        await storage.initialize()
        try:
            await storage.upsert_chunks(
                [make_chunk("preserved guidance evidence", embedding=vector)]
            )
        finally:
            await storage.close()

    asyncio.run(seed())
    with sqlite3.connect(db_path) as db:
        meta_before = db.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall()

    result = runner.invoke(cli, ["embedding-reset", "--mode", "revert-to-stored"], color=True)

    assert result.exit_code == 0, result.output
    assert "Guidance only" in result.output
    assert "does not change embedding settings or a running server" in result.output
    assert "may create or initialize the database" in result.output
    assert "Mismatch remains" in result.output
    assert f"DB stored: {stored.provider}/{stored.model} ({stored.dimension}d)" in result.output
    for key in ("provider", "model", "dimension", "max_sequence_tokens"):
        assert f"embedding.{key} = {getattr(stored, key)!r}" in result.output
    assert embedding_policy_fingerprint(stored) in result.output
    assert "~/.memtomem/config.json" in result.output
    assert "MEMTOMEM_*" in result.output
    assert "policy mismatch" in result.output
    assert "Restart affected servers" in result.output
    assert 'mem_embedding_reset(mode="revert_to_stored")' in result.output
    assert "does not persist settings to config.json" in result.output
    assert "Reverted" not in result.output
    assert "\x1b[32m" not in result.output
    assert config_path.read_bytes() == config_before
    assert config_path.stat().st_mtime_ns == mtime_before
    assert not config_path.with_name(".config.json.lock").exists()

    status = runner.invoke(cli, ["embedding-reset", "--mode", "status"])
    assert status.exit_code == 0, status.output
    assert "Mismatch detected" in status.output
    assert "# show stored settings and recovery instructions" in status.output
    assert "# match DB settings" not in status.output

    async def verify():
        storage = backend(configured)
        await storage.initialize()
        try:
            assert storage.embedding_mismatch is not None
            if scenario == "policy":
                assert storage.embedding_mismatch["policy_mismatch"]
            assert await storage.get_dense_coverage() == {
                "total": 1,
                "with_dense": int(bool(vector)),
            }
            hits = await storage.bm25_search("preserved")
            assert [hit.chunk.content for hit in hits] == ["preserved guidance evidence"]
            if vector:
                hits = await storage.dense_search(vector, top_k=1)
                assert [hit.chunk.content for hit in hits] == ["preserved guidance evidence"]
        finally:
            await storage.close()

    asyncio.run(verify())
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall() == meta_before


@pytest.mark.parametrize(
    ("provider", "model"),
    [("ollama", None), (None, "legacy-model"), ("ollama", ""), ("", "legacy-model")],
)
def test_partial_stamp_status_and_refused_revert_close_storage(
    home, runner, monkeypatch, provider, model
) -> None:
    from memtomem.storage.sqlite_backend import SqliteBackend

    _install(home, runner)
    assert runner.invoke(cli, ["embedding-reset"]).exit_code == 0
    db_path = home / ".memtomem" / "memtomem.db"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "DELETE FROM _memtomem_meta WHERE key IN ('embedding_provider', 'embedding_model')"
        )
        for key, value in (("embedding_provider", provider), ("embedding_model", model)):
            if value is not None:
                db.execute("INSERT INTO _memtomem_meta VALUES (?, ?)", (key, value))
        before = db.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall()
    closed = []
    real_close = SqliteBackend.close

    async def close(storage):
        await real_close(storage)
        closed.append(storage)

    monkeypatch.setattr(SqliteBackend, "close", close)
    reset = AsyncMock(side_effect=AssertionError("refused revert must not reset"))
    monkeypatch.setattr(SqliteBackend, "reset_embedding_meta", reset)
    result = runner.invoke(cli, ["embedding-reset"])
    assert result.exit_code == 0, result.output
    assert "unknown" in result.output and "unavailable" in result.output
    result = runner.invoke(cli, ["embedding-reset", "--mode", "revert-to-stored"])
    assert result.exit_code == 1, result.output
    assert "Cannot revert" in result.output and "unknown" in result.output
    assert "apply-current" in result.output
    assert "Reverted runtime" not in result.output
    assert len(closed) == 2 and all(storage._db is None for storage in closed)
    reset.assert_not_awaited()
    with sqlite3.connect(db_path) as db:
        assert db.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall() == before


# ── #2423: the reset's wording follows what the store actually holds ─────────

_E5 = "intfloat/multilingual-e5-small"


def _stamp_1024(db_path, *, content: str | None) -> None:
    """Stamp ``db_path`` 1024/bge-m3, the issue's first step.

    ``content="chunk"`` adds one chunk with its vector, ``content="orphan"``
    one vector row with no chunk, ``None`` neither.
    """
    from memtomem.config import StorageConfig
    from memtomem.storage.sqlite_backend import SqliteBackend

    async def run() -> None:
        storage = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=1024,
            embedding_provider="onnx",
            embedding_model="bge-m3",
        )
        await storage.initialize()
        try:
            if content == "chunk":
                await storage.upsert_chunks([make_chunk("stamp probe", embedding=[0.1] * 1024)])
        finally:
            await storage.close()

    asyncio.run(run())
    if content == "orphan":
        import struct

        import sqlite_vec

        db = sqlite3.connect(db_path)
        db.enable_load_extension(True)
        sqlite_vec.load(db)
        db.execute(
            "INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)",
            (987, struct.pack("1024f", *([0.2] * 1024))),
        )
        db.commit()
        db.close()


def _switch_config(home, db_path) -> None:
    """Point the config at e5-small/384 without indexing anything."""
    path = home / ".memtomem" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "storage": {"sqlite_path": db_path.as_posix()},
                "embedding": {"provider": "onnx", "model": _E5, "dimension": 384},
            }
        ),
        encoding="utf-8",
    )


def _counts(db_path) -> tuple[int, int]:
    import sqlite_vec

    db = sqlite3.connect(db_path)
    db.enable_load_extension(True)
    sqlite_vec.load(db)
    try:
        chunks = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        vectors = db.execute("SELECT count(*) FROM chunks_vec").fetchone()[0]
    finally:
        db.close()
    return chunks, vectors


def test_empty_store_reset_says_nothing_is_deleted(home, runner: CliRunner) -> None:
    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content=None)
    _switch_config(home, db_path)
    assert _counts(db_path) == (0, 0)

    status = runner.invoke(cli, ["embedding-reset"])
    assert status.exit_code == 0, status.output
    assert "Mismatch detected!" in status.output
    assert "this store currently holds no chunks or vectors" in status.output
    assert "destructive" not in status.output

    cancelled = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current"], input="n\n")
    assert cancelled.exit_code == 0, cancelled.output
    assert (
        "This store currently holds no chunks or vectors. Reset DB to "
        "onnx/intfloat/multilingual-e5-small (384d). Continue?"
    ) in " ".join(cancelled.output.split())
    assert "DELETE all vectors" not in cancelled.output
    assert "Cancelled." in cancelled.output

    applied = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])
    assert applied.exit_code == 0, applied.output
    assert "No chunks or vectors were found when checked before the reset" in applied.output
    assert "All vectors deleted" not in applied.output
    assert runner.invoke(cli, ["embedding-reset"]).output.count("No mismatch") == 1


@pytest.mark.parametrize(
    ("content", "expected_counts", "cost"),
    [
        (
            "chunk",
            (1, 1),
            "Reset drops 1 vector row(s); 1 chunk(s) stay but need "
            "`mm index --force <path>` to re-embed.",
        ),
        ("orphan", (0, 1), "Reset drops 1 vector row(s); no chunks to re-index."),
    ],
    ids=["chunk-with-vector", "orphan-vector"],
)
def test_store_with_rows_keeps_the_destructive_wording(
    home, runner: CliRunner, content, expected_counts, cost
) -> None:
    """A chunk or an orphan vector each make the reset delete something."""
    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content=content)
    _switch_config(home, db_path)
    assert _counts(db_path) == expected_counts

    status = runner.invoke(cli, ["embedding-reset"])
    assert status.exit_code == 0, status.output
    assert "# reset DB (destructive, re-index needed)" in status.output
    assert cost in " ".join(status.output.split())
    assert "currently holds no chunks" not in status.output

    cancelled = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current"], input="n\n")
    assert "This will DELETE all vectors" in cancelled.output
    assert "currently holds no chunks" not in cancelled.output

    applied = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])
    assert applied.exit_code == 0, applied.output
    assert "All vectors deleted" in applied.output


def test_unreadable_counts_are_not_treated_as_empty(home, runner, monkeypatch) -> None:
    from memtomem.storage.sqlite_backend import SqliteBackend

    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content=None)
    _switch_config(home, db_path)
    monkeypatch.setattr(
        SqliteBackend, "get_stats", AsyncMock(side_effect=RuntimeError("stats unavailable"))
    )

    status = runner.invoke(cli, ["embedding-reset"])
    assert status.exit_code == 0, status.output
    assert "# reset DB (destructive, re-index needed)" in status.output
    assert "currently holds no chunks" not in status.output
    cancelled = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current"], input="n\n")
    assert "This will DELETE all vectors" in cancelled.output


def test_a_file_uri_store_is_refused_without_a_traceback(home, runner: CliRunner) -> None:
    """A ``file:`` sqlite_path is refused with its remedy, as a CLI error (#3977)."""
    config = home / ".memtomem" / "config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"storage": {"sqlite_path": "file:literal.db"}}), encoding="utf-8")

    result = runner.invoke(cli, ["embedding-reset", "--mode", "status"])

    assert result.exit_code == 1, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

    assert FILE_URI_STORE_REFUSAL in result.output
    assert "Hint: check the active configuration with `mm config show`" in result.output
    assert not (home / "file:literal.db").exists()


# ── #4325: a rejected [embedding] section is not a reset target ──────────────


def _reject_embedding(home, layer: str, **config: object) -> str:
    """Make *layer* carry an E5 section with the wrong dimension; return its label."""
    bad = {"embedding": {"provider": "onnx", "model": _E5, "dimension": 1024}}
    root = home / ".memtomem"
    root.mkdir(parents=True, exist_ok=True)
    if layer == "config.json":
        (root / "config.json").write_text(json.dumps({**config, **bad}), encoding="utf-8")
        return "config.json"
    (root / "config.d").mkdir()
    (root / "config.d" / "10-embedding.json").write_text(json.dumps(bad), encoding="utf-8")
    good = {"embedding": {**bad["embedding"], "dimension": 384}}
    (root / "config.json").write_text(json.dumps({**config, **good}), encoding="utf-8")
    return "config.d/10-embedding.json"


def _meta(db_path) -> list[tuple[str, str]]:
    with sqlite3.connect(db_path) as db:
        return db.execute("SELECT * FROM _memtomem_meta ORDER BY key").fetchall()


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
def test_apply_current_refuses_a_rejected_embedding_section(
    home, runner: CliRunner, layer: str
) -> None:
    """``--yes`` used to reset to what was left without the section, vectors included.

    The ``config.d`` case has a valid ``config.json`` on top: a destructive
    reset has nothing to compare the effective values with, so any rejected
    embedding layer stops it.
    """
    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content="chunk")
    label = _reject_embedding(home, layer)
    before = _meta(db_path)
    assert _counts(db_path) == (1, 1)

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 1, result.output
    assert f"[embedding] in {label}" in result.stderr
    assert "dimension=384" in result.stderr
    assert "no vectors were deleted" in result.stderr
    assert "do not reset. Otherwise run this command again" in result.stderr
    # The generic ConfigError hint names config.json and ``mm init``; neither
    # repairs a fragment.
    assert "Hint:" not in result.stderr
    assert "DB reset to" not in result.output
    assert _counts(db_path) == (1, 1)
    assert _meta(db_path) == before


def test_apply_current_refuses_before_opening_the_store(home, runner: CliRunner) -> None:
    _reject_embedding(home, "config.json")

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 1, result.output
    assert not (home / ".memtomem" / "memtomem.db").exists()


def test_apply_current_works_again_once_the_section_is_fixed(home, runner: CliRunner) -> None:
    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content="chunk")
    _reject_embedding(home, "config.json")
    apply = ["embedding-reset", "--mode", "apply-current", "--yes"]
    assert runner.invoke(cli, apply).exit_code == 1
    _switch_config(home, db_path)

    result = runner.invoke(cli, apply)

    assert result.exit_code == 0, result.output
    assert f"DB reset to onnx/{_E5} (384d)" in result.output


def test_another_rejected_section_does_not_block_the_reset(home, runner: CliRunner) -> None:
    from memtomem.config_signature import build_fresh_config

    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True)
    _stamp_1024(db_path, content="chunk")
    _switch_config(home, db_path)
    path = home / ".memtomem" / "config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**data, "search": {"cache_ttl": "invalid"}}), encoding="utf-8")
    cfg = build_fresh_config(migrate=False, strict_overrides=False)
    assert [entry.section for entry in cfg.load_diagnostics] == ["search"]

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 0, result.output
    assert f"DB reset to onnx/{_E5} (384d)" in result.output


@pytest.mark.parametrize("mismatch", [True, False], ids=["mismatch", "no-mismatch"])
def test_status_reports_the_rejected_section_and_offers_no_reset(
    home, runner: CliRunner, mismatch: bool
) -> None:
    db_path = home / ".memtomem" / "memtomem.db"
    if mismatch:
        db_path.parent.mkdir(parents=True)
        _stamp_1024(db_path, content="chunk")
    label = _reject_embedding(home, "config.json")

    result = runner.invoke(cli, ["embedding-reset"])

    assert result.exit_code == 0, result.output
    assert "Embedding Status" in result.stdout
    assert ("Mismatch detected!" in result.stdout) is mismatch
    assert f"[embedding] in {label}" in result.stdout
    assert "dimension=384" in result.stdout
    assert "--mode apply-current" not in result.stdout
    assert "in sync" not in result.stdout
    assert ("--mode revert-to-stored" in result.stdout) is mismatch


# ── #4336: a config file that cannot be used is not a reset target either ────


@pytest.mark.parametrize("layer", ["config.json", "config.d"])
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ('{"embedding": {},}', "not valid JSON"),
        ("[]", "not a JSON object"),
        ('{"embedding": "onnx"}', "not a JSON object"),
    ],
    ids=["syntax", "root", "section"],
)
def test_apply_current_refuses_an_unusable_config_file(
    home, runner: CliRunner, layer: str, text: str, reason: str
) -> None:
    root = home / ".memtomem"
    db_path = root / "memtomem.db"
    label = "config.json" if layer == "config.json" else "config.d/10-bad.json"
    (root / label).parent.mkdir(parents=True)
    _stamp_1024(db_path, content="chunk")
    (root / label).write_text(text, encoding="utf-8")
    before = _meta(db_path)

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 1, result.output
    (refusal,) = [ln for ln in result.stderr.splitlines() if ln.startswith("Error: ")]
    assert "no vectors were deleted" in refusal
    assert f"{label}: {reason}" in refusal
    assert _counts(db_path) == (1, 1)
    assert _meta(db_path) == before

    status = runner.invoke(cli, ["embedding-reset"])
    assert status.exit_code == 0, status.output
    assert f"{label}: {reason}" in status.stdout
    assert "--mode apply-current" not in status.stdout


def test_an_unusable_config_refuses_before_opening_the_store(home, runner: CliRunner) -> None:
    root = home / ".memtomem"
    root.mkdir()
    (root / "config.json").write_text("{", encoding="utf-8")

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 1, result.output
    assert not (root / "memtomem.db").exists()


def test_a_missing_config_file_still_allows_the_reset(home, runner: CliRunner) -> None:
    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir()
    _stamp_1024(db_path, content="chunk")

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 0, result.output
    assert "DB reset to none/" in result.output


# ── #4335: an incomplete configured identity is not a reset target ──────────


@pytest.mark.parametrize("provider", ["openai", "ollama"])
@pytest.mark.parametrize("model", ["", "   "], ids=["empty", "whitespace"])
def test_apply_current_refuses_real_provider_without_model(
    home, runner: CliRunner, provider: str, model: str
) -> None:
    """Resetting to a real provider with no model name must refuse before
    touching vectors or overwriting ``embedding_provider`` (#4335)."""
    from memtomem.config import StorageConfig
    from memtomem.storage.sqlite_backend import SqliteBackend

    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    async def seed() -> None:
        storage = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=8,
            embedding_provider="ollama",
            embedding_model="model-a",
            embedding_policy_fingerprint="ollama:v1",
        )
        await storage.initialize()
        try:
            await storage.upsert_chunks([make_chunk("kept chunk", embedding=[0.1] * 8)])
        finally:
            await storage.close()

    asyncio.run(seed())
    before = _meta(db_path)
    assert _counts(db_path) == (1, 1)

    (home / ".memtomem" / "config.json").write_text(
        json.dumps(
            {
                "storage": {"sqlite_path": db_path.as_posix()},
                "embedding": {"provider": provider, "model": model, "dimension": 8},
            }
        ),
        encoding="utf-8",
    )

    apply_res = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])
    assert apply_res.exit_code == 1, apply_res.output
    assert "embedding.model" in apply_res.stderr
    assert provider in apply_res.stderr
    assert "no vectors were deleted" in apply_res.stderr
    # Restoring the stored model needs no reset, so the retry is conditional.
    assert "do not reset. Otherwise run this command again" in apply_res.stderr
    assert "DB reset to" not in apply_res.stdout
    assert _counts(db_path) == (1, 1)
    assert _meta(db_path) == before

    status_res = runner.invoke(cli, ["embedding-reset", "--mode", "status"])
    assert status_res.exit_code == 0, status_res.output
    assert "Configured embedding identity is incomplete!" in status_res.stdout
    assert "embedding.model" in status_res.stdout
    assert "--mode apply-current" not in status_res.stdout
    assert "in sync" not in status_res.stdout
    assert "--mode revert-to-stored" in status_res.stdout


def test_apply_current_refuses_incomplete_identity_before_opening_store(
    home, runner: CliRunner
) -> None:
    root = home / ".memtomem"
    root.mkdir(parents=True, exist_ok=True)
    (root / "config.json").write_text(
        json.dumps({"embedding": {"provider": "openai", "model": "", "dimension": 8}}),
        encoding="utf-8",
    )

    result = runner.invoke(cli, ["embedding-reset", "--mode", "apply-current", "--yes"])

    assert result.exit_code == 1, result.output
    assert "embedding.model" in result.stderr
    assert not (root / "memtomem.db").exists()


def test_status_reports_incomplete_same_provider_as_mismatch(home, runner: CliRunner) -> None:
    """Even when the store already records ``openai/model-a``, configuring
    ``openai/""`` must not report ``No mismatch — DB and config are in sync``."""
    from memtomem.config import StorageConfig
    from memtomem.storage.sqlite_backend import SqliteBackend

    db_path = home / ".memtomem" / "memtomem.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    async def seed() -> None:
        storage = SqliteBackend(
            StorageConfig(sqlite_path=db_path),
            dimension=8,
            embedding_provider="openai",
            embedding_model="model-a",
            embedding_policy_fingerprint="openai:v1",
        )
        await storage.initialize()
        await storage.close()

    asyncio.run(seed())
    (home / ".memtomem" / "config.json").write_text(
        json.dumps(
            {
                "storage": {"sqlite_path": db_path.as_posix()},
                "embedding": {"provider": "openai", "model": "", "dimension": 8},
            }
        ),
        encoding="utf-8",
    )

    status_res = runner.invoke(cli, ["embedding-reset", "--mode", "status"])
    assert status_res.exit_code == 0, status_res.output
    assert "Mismatch detected!" in status_res.stdout
    assert "embedding.model" in status_res.stdout
    assert "in sync" not in status_res.stdout
    assert "--mode apply-current" not in status_res.stdout
