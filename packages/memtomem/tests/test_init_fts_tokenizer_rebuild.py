"""``mm init`` rebuilds the FTS index when it changes the effective tokenizer.

Regression for #4089. A preset switch (Korean-optimized ``kiwipiepy`` ↔
Minimal / English ``unicode61``) wrote ``search.tokenizer`` but left the
SQLite FTS index built with the previous tokenizer, so BM25 keyword search
silently missed notes until the user ran ``mm config set search.tokenizer``.
English ↔ Korean-optimized share one embedding model, so ``mm init`` reported
no embedding mismatch for that switch and said nothing about the index.

Every test here goes through the real CLI group (``mm init`` / ``mm add`` /
``mm search`` / ``mm config set`` / ``mm embedding-reset``) against a
temporary HOME and a real SQLite file, and judges the outcome by what a
search returns or by what is stored in ``chunks_fts`` — not by whether a
rebuild function was called. The Korean measurements disable dense search
(``MEMTOMEM_SEARCH__ENABLE_DENSE=false``), because a dense hit hides a BM25
miss (the issue's own note).

Hermetic: no embedding model is built (``create_embedder`` is guarded to the
``none`` provider), the fastembed cache is pointed into the temp dir, and no
provider memory folder or editor account is inspected.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from importlib.metadata import version
from pathlib import Path

import pytest
from click.testing import CliRunner

from helpers import set_home

# kiwipiepy 0.25 and 0.26 split these words alike; after ``결제`` they did not (#4602).
NOTE_GATEWAY = "게이트웨이는 카나리 배포를 사용합니다."
NOTE_HEARD = "회의 내용을 들었습니다."
NOTES = (NOTE_GATEWAY, NOTE_HEARD)

# ``듣다`` against a kiwipiepy index: the query splits to ``듣* 다*`` and the
# note stores ``듣``; a unicode61 index holds ``들었습니다.`` whole, so the
# prefix ``듣*`` finds nothing.
QUERY_HEARD = "듣다"
# ``게이트웨이는`` the other way round: unicode61 keeps the word whole, a
# kiwipiepy index stores ``게이트웨이 는``.
QUERY_GATEWAY = "게이트웨이는"

REBUILT = "FTS index rebuilt with"
PENDING = "keyword (FTS) index was not rebuilt"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated HOME with a cwd beside it, and no way out to a model.

    Provider memory folders are "none detected" so the English / Korean
    presets add nothing from the developer's real ``~/.claude`` or ``~/.codex``.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    set_home(monkeypatch, fake_home)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    # ``mm add`` / ``mm search`` gate on this import-time constant (the same
    # three-layer isolation as ``test_cli_index_noop_e2e``); a module imported
    # under another test's HOME would otherwise answer "not configured".
    from memtomem.cli import _bootstrap

    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", fake_home / ".memtomem" / "config.json")

    monkeypatch.setattr(
        "memtomem.config._detect_provider_dirs",
        lambda: {"claude-memory": [], "claude-plans": [], "codex": []},
    )
    # BM25 only: a dense hit alone returns the row and hides the miss.
    monkeypatch.setenv("MEMTOMEM_SEARCH__ENABLE_DENSE", "false")
    monkeypatch.setenv("MEMTOMEM_FASTEMBED_CACHE", str(tmp_path / "fastembed-cache"))
    for name in ("MEMTOMEM_SEARCH__TOKENIZER", "MEMTOMEM_STORAGE__SQLITE_PATH"):
        monkeypatch.delenv(name, raising=False)

    # No test here may build a real embedder: that downloads a model. The
    # ``none`` provider's NoopEmbedder is the only one allowed through.
    from memtomem.runtime import components

    real_create_embedder = components.create_embedder

    def _no_real_embedder(embedding_config):
        assert embedding_config.provider == "none", (
            f"this test tried to build a {embedding_config.provider} embedder"
        )
        return real_create_embedder(embedding_config)

    monkeypatch.setattr(components, "create_embedder", _no_real_embedder)
    return fake_home


@pytest.fixture
def onnx_extra() -> None:
    """``mm init --non-interactive`` refuses the English / Korean presets
    without the ``onnx`` extra, so those tests need it installed."""
    if importlib.util.find_spec("fastembed") is None:
        pytest.skip("the onnx extra (fastembed) is not installed")


def _mm(*args: str, input: str | None = None):
    from memtomem.cli import cli

    return CliRunner().invoke(cli, list(args), input=input)


class Store:
    """One ``mm`` installation: a HOME, a memory dir and a database."""

    def __init__(self, home: Path, db: Path | None = None) -> None:
        self.home = home
        self.memory_dir = home / "cwd" / "memories"
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.db = db or home / "data" / "memtomem.db"

    def init(self, *extra: str, input: str | None = None):
        """``mm init`` with this store's paths. Scripted, unless *input* is
        given — then the wizard runs and reads *input*."""
        args = ["init"] if input is not None else ["init", "--non-interactive"]
        args += [
            "--memory-dir",
            str(self.memory_dir),
            "--db-path",
            str(self.db),
            "--mcp",
            "skip",
            *extra,
        ]
        return _mm(*args, input=input)

    def config_tokenizer(self) -> str:
        data = json.loads((self.home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
        return data["search"]["tokenizer"]

    def search_hits(self, query: str) -> int:
        """Hits from ``mm search``: what a user sees, with dense search off."""
        result = _mm("search", query, "--json")
        assert result.exit_code == 0, result.output
        return len(json.loads(result.stdout))

    def fts_terms(self) -> dict[int, str]:
        """The terms stored in the FTS index, by chunk rowid."""
        conn = sqlite3.connect(self.db)
        try:
            return dict(conn.execute("SELECT rowid, content FROM chunks_fts ORDER BY rowid"))
        finally:
            conn.close()

    def record(self) -> str | None:
        """The store's record of the tokenizers that wrote its index (#3404)."""
        with closing(sqlite3.connect(self.db)) as conn:
            row = conn.execute(
                "SELECT value FROM _memtomem_meta WHERE key='fts_tokenizers'"
            ).fetchone()
        return row[0] if row else None

    def set_record(self, value: str | None) -> None:
        """Replace that record; ``None`` makes the store one from before it."""
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM _memtomem_meta WHERE key='fts_tokenizers'")
            if value is not None:
                conn.execute("INSERT INTO _memtomem_meta VALUES ('fts_tokenizers', ?)", (value,))
            conn.commit()

    def stored_dimension(self) -> int:
        conn = sqlite3.connect(self.db)
        try:
            row = conn.execute(
                "SELECT value FROM _memtomem_meta WHERE key='embedding_dimension'"
            ).fetchone()
            return int(row[0]) if row else -1
        finally:
            conn.close()


def _seed_notes(notes: tuple[str, ...] = NOTES) -> None:
    """``mm add`` each note under whatever config is in effect."""
    for note in notes:
        result = _mm("add", note, "--json")
        assert result.exit_code == 0, result.output


def _bm25_hits(query: str) -> int:
    """BM25 hits under the config a fresh process loads (file + environment).

    Storage level, so it needs no embedder: used where the saved provider is
    ``onnx`` and ``mm search`` would build the model first.
    """
    from memtomem.cli.config_cmd import _fresh_effective_config
    from memtomem.storage.factory import create_storage

    storage = create_storage(_fresh_effective_config())

    async def _run() -> int:
        try:
            await storage.initialize()
            return len(await storage.bm25_search(query))
        finally:
            await storage.close()

    return asyncio.run(_run())


def _minimal_store_with_notes(home: Path, db: Path | None = None) -> Store:
    """A BM25-only install with the two notes indexed under ``unicode61``."""
    store = Store(home, db)
    assert store.init("--preset", "minimal").exit_code == 0
    _seed_notes()
    assert len(store.fts_terms()) == len(NOTES)
    return store


# ---------------------------------------------------------------------------
# 1. English <-> Korean, same embeddings: the index follows the preset
# ---------------------------------------------------------------------------


class TestSwitchWithoutEmbeddingMismatch:
    """Both sides use ``--provider none``: no embedding mismatch is reported
    and no model exists — the issue's "no mismatch" English <-> Korean switch
    reduced to what a download-free ``mm search`` can measure."""

    def test_korean_to_english_restores_the_missed_note(self, home: Path) -> None:
        """Index built with kiwipiepy, then ``mm init`` switches to English.

        Control first: the starting index is built with the source tokenizer
        explicitly and finds ``듣다``; the same notes under unicode61 find
        ``게이트웨이는``. After ``mm init --preset english`` alone they have to
        be found too — the row was missed before (#4089)."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        assert "게이트웨이 는" in " ".join(store.fts_terms().values())
        assert store.search_hits(QUERY_HEARD) == 1

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert "Existing DB detected" not in result.output
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert "게이트웨이 는" not in " ".join(store.fts_terms().values())
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in result.output

    def test_broken_fragment_before_init_names_a_working_rebuild(self, home: Path) -> None:
        """A ``config.d`` file broken before init skips the rebuild (#4337).

        The printed command has to rebuild it: a store from before the
        tokenizer record would not be rebuilt by running init again."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        fragment = home / ".memtomem" / "config.d" / "broken.json"
        fragment.parent.mkdir(exist_ok=True)
        fragment.write_text('{"storage": ', encoding="utf-8")

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert REBUILT not in result.output
        # The path is confirmed before the status command, which opens the store.
        advice = next(ln for ln in result.output.splitlines() if "config show' first" in ln)
        commands = [shlex.split(cmd) for cmd in re.findall(r"'([^']+)'", advice)]
        shown, status, rebuild = (cmd[cmd.index("mm") + 1 :] for cmd in commands)
        assert shown == ["config", "show"]
        assert status == ["embedding-reset", "--mode", "status"]
        fragment.unlink()
        assert store.search_hits(QUERY_GATEWAY) == 0
        assert _mm(*rebuild).exit_code == 0
        assert store.search_hits(QUERY_GATEWAY) == 1

    def test_english_to_korean_restores_the_missed_note(self, home: Path) -> None:
        """Index built with unicode61, then ``mm init`` switches to Korean."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "english", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "unicode61").exit_code == 0
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert store.search_hits(QUERY_HEARD) == 0

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert "Existing DB detected" not in result.output
        assert store.search_hits(QUERY_HEARD) == 1
        assert "듣 었" in " ".join(store.fts_terms().values())
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in result.output

    def test_onnx_presets_switch_rebuilds_the_index(self, home: Path, onnx_extra: None) -> None:
        """The issue's exact presets: English <-> Korean-optimized, both
        ``onnx/multilingual-e5-small``.

        The store is stamped ``onnx/384`` the documented way (embedding reset
        over notes indexed while BM25-only), so the switch reports no
        embedding mismatch. BM25 is measured at the storage level because
        ``mm search`` under an ``onnx`` config builds the model first."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "english").exit_code == 0
        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        assert store.stored_dimension() == 384
        assert _mm("config", "set", "search.tokenizer", "unicode61").exit_code == 0
        assert _bm25_hits(QUERY_GATEWAY) == 1
        assert _bm25_hits(QUERY_HEARD) == 0

        result = store.init("--preset", "korean")

        assert result.exit_code == 0, result.output
        assert "Existing DB detected" not in result.output
        assert _bm25_hits(QUERY_HEARD) == 1
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in result.output

        back = store.init("--preset", "english")

        assert back.exit_code == 0, back.output
        assert _bm25_hits(QUERY_GATEWAY) == 1
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in back.output

        # Nothing above fetched a model.
        cache = home.parent / "fastembed-cache"
        assert not cache.exists() or not any(cache.iterdir())


# ---------------------------------------------------------------------------
# 2. Only an existing target database with a changed effective tokenizer
# ---------------------------------------------------------------------------


class TestRebuildScope:
    def test_return_to_a_store_built_with_another_tokenizer(self, home: Path) -> None:
        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        assert store.search_hits(QUERY_HEARD) == 1

        other = Store(home, home / "data" / "other.db")
        assert other.init("--preset", "minimal").exit_code == 0
        assert not other.db.exists()
        # Both init calls select unicode61, but the first DB still has Korean terms.
        result = store.init("--preset", "minimal")

        assert result.exit_code == 0, result.output
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert not other.db.exists()

    @pytest.mark.parametrize("effective_dimension", [0, 384])
    def test_only_the_active_database_can_block_the_rebuild(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        effective_dimension: int,
    ) -> None:
        saved = _minimal_store_with_notes(home)
        active = Store(home, home / "data" / "active.db")
        shutil.copy2(saved.db, active.db)
        assert saved.init("--preset", "english").exit_code == 0
        # Give only one of the two stores the dimension required by the preset.
        if effective_dimension == 384:
            monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(active.db))
        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(active.db))
        assert active.stored_dimension() == effective_dimension
        saved_before = saved.fts_terms()
        active_before = active.fts_terms()

        result = saved.init("--preset", "korean")

        assert result.exit_code == 0, result.output
        assert saved.fts_terms() == saved_before
        assert active.stored_dimension() == effective_dimension
        if effective_dimension == 384:
            assert "mm embedding-reset --mode apply-current" not in result.output
            assert REBUILT in result.output
            assert _bm25_hits(QUERY_HEARD) == 1
        else:
            assert PENDING in result.output
            assert "1. mm embedding-reset --mode apply-current" in result.output
            assert "2. mm config set search.tokenizer kiwipiepy" in result.output
            assert active.fts_terms() == active_before

    def test_korean_to_minimal_keeps_the_vector_index(self, home: Path, onnx_extra: None) -> None:
        import sqlite_vec

        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean").exit_code == 0
        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        assert _bm25_hits(QUERY_HEARD) == 1
        # Seed one real vector without downloading the model.
        vector = sqlite_vec.serialize_float32([0.01] * 384)
        with closing(sqlite3.connect(store.db)) as db:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            rowid = db.execute("SELECT rowid FROM chunks LIMIT 1").fetchone()[0]
            db.execute("INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)", (rowid, vector))
            db.commit()

        result = store.init("--preset", "minimal")

        assert result.exit_code == 0, result.output
        assert PENDING not in result.output
        assert store.stored_dimension() == 384
        assert store.search_hits(QUERY_GATEWAY) == 1
        with closing(sqlite3.connect(store.db)) as db:
            db.enable_load_extension(True)
            sqlite_vec.load(db)
            assert db.execute("SELECT rowid, embedding FROM chunks_vec").fetchall() == [
                (rowid, vector)
            ]

    def test_fresh_install_creates_no_database(self, home: Path) -> None:
        """No database at the target path: nothing to rebuild, none is created."""
        store = Store(home)

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert REBUILT not in result.output
        assert not store.db.exists()

    def test_a_matching_index_is_not_rebuilt(self, home: Path) -> None:
        """Re-running a preset that changes nothing rebuilds nothing, so
        ``mm init`` does not repeat the expensive step on every run."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "english", "--provider", "none").exit_code == 0

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert REBUILT not in result.output
        assert PENDING not in result.output

    @pytest.mark.parametrize("record", [None, "mecab"], ids=["missing", "unrecognised"])
    def test_a_stale_index_without_a_usable_record_is_left_alone(
        self, home: Path, record: str | None
    ) -> None:
        """Nothing says that it is stale, and a rebuild on every run would be
        the price of guessing. Its repair stays ``mm config set``."""
        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        # The state #4089 used to leave behind: unicode61 configured, index kiwipiepy.
        config_path = home / ".memtomem" / "config.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        data["search"]["tokenizer"] = "unicode61"
        config_path.write_text(json.dumps(data), encoding="utf-8")
        assert store.search_hits(QUERY_GATEWAY) == 0
        store.set_record(record)
        before = store.fts_terms()

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert store.config_tokenizer() == "unicode61"
        assert REBUILT not in result.output
        assert PENDING not in result.output
        assert store.fts_terms() == before
        assert store.search_hits(QUERY_GATEWAY) == 0

    def test_unreadable_previous_config_is_rebuilt_rather_than_trusted(self, home: Path) -> None:
        """A config.json that is not JSON is backed up and replaced, and a
        load answers "unicode61" — the default — for the tokenizer the
        previous install used. Unknown counts as changed: the index is
        rebuilt instead of trusted."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        (home / ".memtomem" / "config.json").write_text("{not json", encoding="utf-8")

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert (
            "Search tokenizer: unknown (the previous config was unreadable) -> unicode61"
            in result.output
        )
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in result.output

    def test_environment_override_means_no_change(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``MEMTOMEM_SEARCH__TOKENIZER`` outranks config.json: writing a new
        value to the file does not change what search tokenizes with, so
        there is nothing to rebuild for in a store without a record."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        store.set_record(None)
        before = store.fts_terms()
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "unicode61")

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert store.config_tokenizer() == "unicode61"
        assert REBUILT not in result.output
        assert store.fts_terms() == before

    def test_environment_named_database_is_the_one_rebuilt(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``MEMTOMEM_STORAGE__SQLITE_PATH`` outranks the saved path: the
        database search reads is that one, so it is the one rebuilt. The path
        ``mm init`` was given keeps the index it had."""
        saved = _minimal_store_with_notes(home)
        effective = Store(home, home / "data" / "effective.db")
        # Under the override, ``mm add`` indexes the memory file — by now four
        # entries — into ``effective.db`` and nothing reaches ``saved.db``.
        monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(effective.db))
        _seed_notes()
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        monkeypatch.delenv("MEMTOMEM_STORAGE__SQLITE_PATH")
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        saved_before = saved.fts_terms()
        effective_before = effective.fts_terms()
        assert len(saved_before) == len(NOTES) < len(effective_before)
        assert "게이트웨이 는" in " ".join(effective_before.values())
        monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(effective.db))

        result = saved.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert f"{REBUILT} unicode61 ({len(effective_before)} chunks)" in result.output
        assert "게이트웨이 는" not in " ".join(effective.fts_terms().values())
        assert saved.fts_terms() == saved_before

    def test_a_different_database_is_left_alone(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pointing ``mm init`` at a second database rebuilds that one — it
        was indexed under the old tokenizer too — and the first keeps its index."""
        first = _minimal_store_with_notes(home)
        assert first.init("--preset", "korean", "--provider", "none").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        first_before = first.fts_terms()

        second = Store(home, home / "data" / "second.db")
        monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(second.db))
        _seed_notes()  # indexed with kiwipiepy, the tokenizer in effect
        monkeypatch.delenv("MEMTOMEM_STORAGE__SQLITE_PATH")
        second_before = second.fts_terms()
        assert "게이트웨이 는" in " ".join(second_before.values())

        result = second.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert f"{REBUILT} unicode61 ({len(second_before)} chunks)" in result.output
        assert "게이트웨이 는" not in " ".join(second.fts_terms().values())
        # Every gateway chunk — the memory file now holds the note twice — is found.
        gateway_chunks = sum("게이트웨이" in terms for terms in second_before.values())
        assert gateway_chunks == 2
        assert second.search_hits(QUERY_GATEWAY) == gateway_chunks
        assert first.fts_terms() == first_before


# ---------------------------------------------------------------------------
# 3. Minimal -> Korean: the embedding mismatch has to be resolved first
# ---------------------------------------------------------------------------


class TestMinimalToKoreanDimensionConflict:
    """Minimal stores ``provider=none`` / dim 0; Korean configures ``onnx`` /
    384. The ordinary open the rebuild uses refuses that mismatch, so the
    rebuild has to wait for the embedding reset — it must not bypass the
    guard, and the user must be told."""

    def test_non_interactive_saves_config_and_names_the_ordered_recovery(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.storage.sqlite_backend import SqliteBackend

        store = _minimal_store_with_notes(home)
        before = store.fts_terms()
        rebuilds: list[str] = []

        async def _refusing_rebuild(self, **kwargs):
            rebuilds.append("rebuild_fts")
            raise AssertionError("the rebuild must not run over an unresolved mismatch")

        monkeypatch.setattr(SqliteBackend, "rebuild_fts", _refusing_rebuild)

        result = store.init("--preset", "korean")

        assert result.exit_code == 0, result.output
        # The configuration is saved ...
        assert store.config_tokenizer() == "kiwipiepy"
        # ... the mismatch is reported the way it always was, without a reset ...
        assert "Existing DB detected" in result.output
        assert "mm embedding-reset --mode apply-current" in result.output
        assert store.stored_dimension() == 0
        # ... and the pending index is named with commands that work in order.
        assert PENDING in result.output
        assert "1. mm embedding-reset --mode apply-current" in result.output
        assert "2. mm config set search.tokenizer kiwipiepy" in result.output
        assert REBUILT not in result.output
        assert "rebuild failed" not in result.output
        assert rebuilds == []
        assert store.fts_terms() == before

    def test_printed_recovery_commands_restore_the_note_in_order(self, home: Path) -> None:
        """Following the printed commands, in the printed order, ends with a
        kiwipiepy index that finds ``듣다``."""
        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean").exit_code == 0

        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        # The reset alone leaves the index as it was.
        assert _bm25_hits(QUERY_HEARD) == 0
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0

        assert _bm25_hits(QUERY_HEARD) == 1

    def test_interactive_declined_reset_leaves_the_index_pending(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _minimal_store_with_notes(home)
        before = store.fts_terms()
        # A legacy store may have no recorded policy. Checking whether it
        # can rebuild FTS must not stamp the policy the user just declined.
        policy_keys = ("embedding_policy_fingerprint", "embedding_max_sequence_tokens")
        with closing(sqlite3.connect(store.db)) as db:
            db.execute("DELETE FROM _memtomem_meta WHERE key IN (?, ?)", policy_keys)
            db.commit()

        # Wizard: memory dir, MCP "3" (skip), vector reset "n".
        result = store.init("--preset", "korean", input=f"{store.memory_dir}\n3\nn\n")

        assert result.exit_code == 0, result.output
        assert "Skipped" in result.output
        assert "Vector index reset" not in result.output
        with closing(sqlite3.connect(store.db)) as db:
            assert not db.execute(
                "SELECT key FROM _memtomem_meta WHERE key IN (?, ?)", policy_keys
            ).fetchall()
        assert store.config_tokenizer() == "kiwipiepy"
        assert store.stored_dimension() == 0
        assert PENDING in result.output
        assert "2. mm config set search.tokenizer kiwipiepy" in result.output
        assert REBUILT not in result.output
        assert store.fts_terms() == before

    def test_interactive_accepted_reset_rebuilds_after_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Yes to the vector reset: the reset runs first, the rebuild second."""
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _minimal_store_with_notes(home)

        result = store.init("--preset", "korean", input=f"{store.memory_dir}\n3\ny\n")

        assert result.exit_code == 0, result.output
        assert "Vector index reset" in result.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in result.output
        assert result.output.index("Vector index reset") < result.output.index(REBUILT)
        assert store.stored_dimension() == 384
        assert PENDING not in result.output
        assert _bm25_hits(QUERY_HEARD) == 1


# ---------------------------------------------------------------------------
# 4. A failed rebuild: saved config, working retry, released resources
# ---------------------------------------------------------------------------


class TestFailedRebuild:
    def test_failure_is_reported_and_the_retry_command_works(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.errors import StorageError
        from memtomem.storage.sqlite_backend import SqliteBackend

        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        before = store.fts_terms()
        closed: list[object] = []
        failed_in: list[object] = []
        real_close = SqliteBackend.close

        async def _failing_rebuild(self, **kwargs):
            failed_in.append(self)
            raise StorageError("simulated rebuild failure")

        async def _recording_close(self):
            closed.append(self)
            await real_close(self)

        with monkeypatch.context() as patch:
            patch.setattr(SqliteBackend, "rebuild_fts", _failing_rebuild)
            patch.setattr(SqliteBackend, "close", _recording_close)
            result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 1
        assert store.config_tokenizer() == "unicode61"
        assert "search.tokenizer was saved, but the FTS index rebuild failed" in result.output
        assert "simulated rebuild failure" in result.output
        assert "Re-run 'mm config set search.tokenizer unicode61' to retry." in result.output
        assert REBUILT not in result.output
        # The storage whose rebuild raised was closed. On Windows an open
        # SQLite handle refuses a rename, so the rename below is the resource
        # check; the list only says which close ran.
        assert len(failed_in) == 1
        assert failed_in[0] in closed
        moved = store.db.with_suffix(".db.moved")
        os.replace(store.db, moved)
        os.replace(moved, store.db)
        assert store.fts_terms() == before

        # The retry the message names is a real rebuild.
        retry = _mm("config", "set", "search.tokenizer", "unicode61")

        assert retry.exit_code == 0, retry.output
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in retry.output
        assert store.search_hits(QUERY_GATEWAY) == 1


# ---------------------------------------------------------------------------
# 5. The interactive picker shares the save flow
# ---------------------------------------------------------------------------


def test_interactive_picker_switch_rebuilds_the_index(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default wizard path (preset picker) saves through the same tail as
    ``--non-interactive``, so the rebuild happens there too."""
    monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
    store = _minimal_store_with_notes(home)
    assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
    assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
    assert store.search_hits(QUERY_HEARD) == 1

    # Picker "2" (English), memory dir, MCP "3" (skip).
    result = store.init("--provider", "none", input=f"2\n{store.memory_dir}\n3\n")

    assert result.exit_code == 0, result.output
    assert store.config_tokenizer() == "unicode61"
    assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in result.output
    assert store.search_hits(QUERY_GATEWAY) == 1


# ---------------------------------------------------------------------------
# 6. Post-save failure and missing-tokenizer fallback recovery
# ---------------------------------------------------------------------------


def test_mcp_registration_failure_still_rebuilds_before_retry(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure after ``config.json`` is saved must not strand the old FTS index.

    MCP registration runs after the config write and can raise
    ``click.ClickException``. If index reconciliation waited until after
    registration, retrying with ``--mcp skip`` would see the already-updated
    config, treat the tokenizer as unchanged, and leave the old index in place.
    """
    from memtomem.cli import init_cmd

    store = _minimal_store_with_notes(home)
    assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
    assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
    assert store.search_hits(QUERY_HEARD) == 1
    assert "게이트웨이 는" in " ".join(store.fts_terms().values())

    def _failing_claude_add(cmd: list[str], timeout: int = 30, output: bool = True):
        if cmd[:3] == ["claude", "mcp", "add"]:
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="simulated mcp failure"
            )
        raise AssertionError(f"unexpected subprocess command: {cmd!r}")

    monkeypatch.setattr(init_cmd, "_preflight_mcp_choice", lambda _choice, **_kwargs: True)
    monkeypatch.setattr(init_cmd, "_run", _failing_claude_add)

    failed = _mm(
        "init",
        "--non-interactive",
        "--preset",
        "english",
        "--provider",
        "none",
        "--memory-dir",
        str(store.memory_dir),
        "--db-path",
        str(store.db),
        "--mcp",
        "claude",
    )

    assert failed.exit_code != 0
    assert "Claude MCP registration failed" in failed.output
    assert store.config_tokenizer() == "unicode61"
    assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in failed.output
    assert store.search_hits(QUERY_GATEWAY) == 1

    # Retrying with ``--mcp skip`` now finishes cleanly and keeps the rebuilt index.
    retry = store.init("--preset", "english", "--provider", "none")

    assert retry.exit_code == 0, retry.output
    assert REBUILT not in retry.output
    assert store.search_hits(QUERY_GATEWAY) == 1


def test_unavailable_kiwipiepy_fallback_prints_a_working_recovery_step(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``kiwipiepy`` is unavailable during ``mm init``, the printed recovery
    command must actually rebuild the index once ``kiwipiepy`` is installed.

    "Re-run this command" would not say enough: a later ``mm init`` repairs the
    fallback only through the store's record, which an older store lacks.
    """
    from memtomem.cli import init_cmd
    from memtomem.storage import fts_tokenizer

    store = _minimal_store_with_notes(home)
    assert store.search_hits(QUERY_HEARD) == 0

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean"], None))
        patch.setattr(init_cmd, "_install_extras", lambda *_a, **_kw: False)
        patch.setitem(sys.modules, "kiwipiepy", None)
        patch.setattr(fts_tokenizer, "_kiwi_instance", None)
        patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

        # Interactive preset switch: memory dir, MCP "3" (skip).
        fallback = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    assert fallback.exit_code == 0, fallback.output
    assert store.config_tokenizer() == "kiwipiepy"
    assert f"warning: FTS index rebuilt with unicode61 ({len(NOTES)} chunks)" in fallback.output
    assert "re-run this command" not in fallback.output
    recovery_cmd = "mm config set search.tokenizer kiwipiepy"
    assert recovery_cmd in fallback.output
    # During fallback, the index was built with unicode61, not kiwipiepy.
    assert "게이트웨이 는" not in " ".join(store.fts_terms().values())

    # Simulate installing kiwipiepy (fresh process state with kiwipiepy importable).
    monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

    # Without a record, re-running ``mm init`` skips: config already names kiwipiepy.
    store.set_record(None)
    rerun = store.init("--preset", "korean", "--provider", "none")
    assert rerun.exit_code == 0, rerun.output
    assert REBUILT not in rerun.output
    assert store.search_hits(QUERY_HEARD) == 0

    # Following the printed recovery command actually rebuilds with kiwipiepy.
    recovery = _mm(*recovery_cmd.split()[1:])
    assert recovery.exit_code == 0, recovery.output
    assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in recovery.output
    assert store.search_hits(QUERY_HEARD) == 1


@pytest.mark.parametrize("kind", ["project", "source"])
def test_unavailable_kiwipiepy_fallback_in_checkout_uses_uv_run_mm(
    home: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """In a workspace/project install, the recovery hint must use ``uv run mm``
    instead of bare ``mm`` which can resolve to a separate tool environment."""
    from memtomem.cli import init_cmd
    from memtomem.cli.init_cmd import RuntimeProfile
    from memtomem.storage import fts_tokenizer

    store = _minimal_store_with_notes(home)
    assert store.search_hits(QUERY_HEARD) == 0
    checkout_root = home.parent / f"{kind}-checkout"
    (checkout_root / ".venv").mkdir(parents=True)
    profile = RuntimeProfile(
        cwd_install_type=kind,  # type: ignore[arg-type]
        cwd_install_dir=checkout_root,
        runtime_interpreter=Path(sys.executable),
        workspace_venv_path=checkout_root / ".venv",
        mm_binary_origin="uv-tool",
        runtime_matches_workspace=False,
    )

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean"], None))
        patch.setitem(sys.modules, "kiwipiepy", None)
        patch.setattr(fts_tokenizer, "_kiwi_instance", None)
        patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

        fallback = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    assert fallback.exit_code == 0, fallback.output
    assert store.config_tokenizer() == "kiwipiepy"
    assert f"warning: FTS index rebuilt with unicode61 ({len(NOTES)} chunks)" in fallback.output
    assert (
        "Install it and run 'uv run mm config set search.tokenizer kiwipiepy' "
        "for a kiwipiepy index."
    ) in fallback.output
    assert "'mm config set search.tokenizer kiwipiepy'" not in fallback.output
    assert "re-run this command" not in fallback.output

    fts_tokenizer._kiwi_unavailable = False
    fts_tokenizer._kiwi_instance = None
    recovery = _mm("config", "set", "search.tokenizer", "kiwipiepy")
    assert recovery.exit_code == 0, recovery.output
    assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in recovery.output
    assert store.search_hits(QUERY_HEARD) == 1


def test_unavailable_kiwipiepy_fallback_on_uvx_uses_uvx_config_set(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under ``uvx``, both the fallback warning and the summary extra hint must
    print ``uvx ... memtomem config set search.tokenizer kiwipiepy`` rather than
    re-running ``memtomem init`` (which would skip the rebuild)."""
    import click

    from memtomem.cli import init_cmd
    from memtomem.cli.init_cmd import RuntimeProfile
    from memtomem.storage import fts_tokenizer

    store = _minimal_store_with_notes(home)
    assert store.search_hits(QUERY_HEARD) == 0
    profile = RuntimeProfile(
        cwd_install_type="pypi",
        cwd_install_dir=None,
        runtime_interpreter=Path(sys.executable),
        workspace_venv_path=None,
        mm_binary_origin="uvx",
        runtime_matches_workspace=False,
    )

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean"], None))
        patch.setitem(sys.modules, "kiwipiepy", None)
        patch.setattr(fts_tokenizer, "_kiwi_instance", None)
        patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

        fallback = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    expected_cmd = (
        'uvx --python 3.12 --from "memtomem[all]" memtomem config set search.tokenizer kiwipiepy'
    )
    plain = click.unstyle(fallback.output)
    assert fallback.exit_code == 0, fallback.output
    assert f"warning: FTS index rebuilt with unicode61 ({len(NOTES)} chunks)" in plain
    assert f"Run '{expected_cmd}' for a kiwipiepy index." in plain
    assert "Install it and run" not in plain
    assert "'mm config set search.tokenizer kiwipiepy'" not in plain
    assert f"      → {expected_cmd}" in plain
    assert '"memtomem[all]" memtomem init' not in plain

    fts_tokenizer._kiwi_unavailable = False
    fts_tokenizer._kiwi_instance = None
    recovery = _mm("config", "set", "search.tokenizer", "kiwipiepy")
    assert recovery.exit_code == 0, recovery.output
    assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in recovery.output
    assert store.search_hits(QUERY_HEARD) == 1


def test_unavailable_kiwipiepy_fallback_on_uvx_with_other_missing_extras_surfaces_rebuild_cmd(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``uvx`` lacks both ``korean`` and ``web``, the primary extras hint
    must be ``config set search.tokenizer`` (not ``memtomem init``) through
    the same ``memtomem[all]`` prefix."""
    import click

    from memtomem.cli import init_cmd
    from memtomem.cli.init_cmd import RuntimeProfile
    from memtomem.storage import fts_tokenizer

    store = _minimal_store_with_notes(home)
    profile = RuntimeProfile(
        cwd_install_type="pypi",
        cwd_install_dir=None,
        runtime_interpreter=Path(sys.executable),
        workspace_venv_path=None,
        mm_binary_origin="uvx",
        runtime_matches_workspace=False,
    )

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean", "web"], None))
        patch.setitem(sys.modules, "kiwipiepy", None)
        patch.setattr(fts_tokenizer, "_kiwi_instance", None)
        patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

        fallback = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    expected_cmd = (
        'uvx --python 3.12 --from "memtomem[all]" memtomem config set search.tokenizer kiwipiepy'
    )
    plain = click.unstyle(fallback.output)
    assert fallback.exit_code == 0, fallback.output
    assert f"Run '{expected_cmd}' for a kiwipiepy index." in plain
    assert [line for line in plain.splitlines() if line.startswith("      → ")] == [
        f"      → {expected_cmd}"
    ]
    assert '"memtomem[all]" memtomem init' not in plain
    assert "rebuild keyword index:" not in plain


@pytest.mark.parametrize("missing_extras", [["korean"], ["korean", "web"]])
def test_uvx_later_run_after_fallback_still_suggests_config_set(
    home: Path, monkeypatch: pytest.MonkeyPatch, missing_extras: list[str]
) -> None:
    """A later ``uvx`` init run after a fallback skips the FTS rebuild because
    ``kiwipiepy`` still cannot be loaded, so the missing-extras hint must
    still point to ``config set search.tokenizer kiwipiepy`` rather than ``init``."""
    import click

    from memtomem.cli import init_cmd
    from memtomem.cli.init_cmd import RuntimeProfile
    from memtomem.storage import fts_tokenizer

    store = _minimal_store_with_notes(home)
    profile = RuntimeProfile(
        cwd_install_type="pypi",
        cwd_install_dir=None,
        runtime_interpreter=Path(sys.executable),
        workspace_venv_path=None,
        mm_binary_origin="uvx",
        runtime_matches_workspace=False,
    )

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (missing_extras, None))
        patch.setitem(sys.modules, "kiwipiepy", None)
        patch.setattr(fts_tokenizer, "_kiwi_instance", None)
        patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

        first = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )
        assert first.exit_code == 0, first.output
        assert f"warning: FTS index rebuilt with unicode61 ({len(NOTES)} chunks)" in click.unstyle(
            first.output
        )

        # Second run knows the index is unicode61's and still cannot build another.
        later = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    expected_cmd = (
        'uvx --python 3.12 --from "memtomem[all]" memtomem config set search.tokenizer kiwipiepy'
    )
    plain = click.unstyle(later.output)
    assert later.exit_code == 0, later.output
    assert REBUILT not in plain
    assert "warning: FTS index rebuilt" not in plain
    assert [line for line in plain.splitlines() if line.startswith("      → ")] == [
        f"      → {expected_cmd}"
    ]
    assert '"memtomem[all]" memtomem init' not in plain

    fts_tokenizer._kiwi_unavailable = False
    fts_tokenizer._kiwi_instance = None
    recovery = _mm("config", "set", "search.tokenizer", "kiwipiepy")
    assert recovery.exit_code == 0, recovery.output
    assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in recovery.output
    assert store.search_hits(QUERY_HEARD) == 1


def test_uvx_missing_korean_without_existing_db_keeps_init_hint(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no active database exists yet, a ``uvx`` run missing ``korean``
    still suggests re-running ``memtomem init`` with ``[all]``."""
    import click

    from memtomem.cli import init_cmd
    from memtomem.cli.init_cmd import RuntimeProfile

    store = Store(home, home / "data" / "fresh.db")
    assert not store.db.exists()
    profile = RuntimeProfile(
        cwd_install_type="pypi",
        cwd_install_dir=None,
        runtime_interpreter=Path(sys.executable),
        workspace_venv_path=None,
        mm_binary_origin="uvx",
        runtime_matches_workspace=False,
    )

    with monkeypatch.context() as patch:
        patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
        patch.setattr(init_cmd, "_isatty", lambda: True)
        patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean"], None))

        result = store.init(
            "--preset",
            "korean",
            "--provider",
            "none",
            input=f"{store.memory_dir}\n3\n",
        )

    plain = click.unstyle(result.output)
    assert result.exit_code == 0, result.output
    assert not store.db.exists()
    assert [line for line in plain.splitlines() if line.startswith("      → ")] == [
        '      → uvx --python 3.12 --from "memtomem[all]" memtomem init'
    ]


# ---------------------------------------------------------------------------
# 7. config.json changed while the embedding-reset prompt is open (#4117)
# ---------------------------------------------------------------------------

CHANGED_WHILE_WAITING = "The configuration changed while init was waiting"


def _run_during_reset_prompt(monkeypatch: pytest.MonkeyPatch, action) -> list[bool]:
    """Invoke ``action`` once when the interactive vector-reset prompt opens.

    Returns a list that holds ``True`` once ``action`` has returned: the
    prompt's caller turns any exception into a warning, so a test must check
    that the action really completed.
    """
    import click

    real_confirm = click.confirm
    started: list[bool] = []
    completed: list[bool] = []

    def _confirm(text: str, *args, **kwargs):
        if "vector index now?" in text and not started:
            started.append(True)
            action()
            completed.append(True)
        return real_confirm(text, *args, **kwargs)

    monkeypatch.setattr(click, "confirm", _confirm)
    return completed


def _run_mm_subprocess(
    home: Path, *args: str, unset_env: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Run ``mm`` in a separate process with ``home``'s isolated environment."""
    env = dict(os.environ)
    for name in unset_env:
        env.pop(name, None)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    return subprocess.run(
        [sys.executable, "-c", "from memtomem.cli import cli; cli()", *args],
        env=env,
        cwd=str(home / "cwd"),
        capture_output=True,
        text=True,
        check=False,
    )


def _saved_effective_tokenizer() -> str:
    from memtomem.cli.config_cmd import _fresh_effective_config

    return _fresh_effective_config().search.tokenizer


def _summary_search_line(output: str) -> str:
    """The completion summary's ``Search:`` row."""
    rows = [line.strip() for line in output.splitlines() if line.strip().startswith("Search:")]
    assert len(rows) == 1, rows
    return rows[0]


def _onnx_store(home: Path, db: Path | None = None, *, tokenizer: str) -> Store:
    """A store stamped ``onnx/384`` whose index is built with ``tokenizer``.

    ``mm init --preset minimal`` over it then asks whether to reset the
    vector index — the prompt these tests act under."""
    store = _minimal_store_with_notes(home, db)
    assert store.init("--preset", "english").exit_code == 0
    assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
    assert store.stored_dimension() == 384
    assert _mm("config", "set", "search.tokenizer", tokenizer).exit_code == 0
    return store


def _init_minimal_kiwipiepy(store: Store):
    """``mm init`` writing kiwipiepy; the user declines the vector reset."""
    return store.init(
        "--preset",
        "minimal",
        "--tokenizer",
        "kiwipiepy",
        input=f"{store.memory_dir}\n3\nn\n",
    )


class TestConfigChangedDuringResetPrompt:
    """``mm init`` rebuilds the keyword index after the vector-reset prompt.
    If config.json changed while that prompt was open, the configuration the
    rebuild was planned from is stale: init must not rebuild, and must say how
    to rebuild (#4117)."""

    def test_unchanged_config_rebuilds_the_index(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, onnx_extra: None
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, tokenizer="unicode61")
        completed = _run_during_reset_prompt(monkeypatch, lambda: None)

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING not in result.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)." in result.output
        assert _bm25_hits(QUERY_HEARD) == 1

    def test_concurrent_config_set_survives_and_the_printed_command_rebuilds(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, onnx_extra: None
    ) -> None:
        """The issue's case: ``mm config set search.tokenizer`` in another
        process while init waits. Its tokenizer and its rebuild stand; init
        prints a command that rebuilds for the tokenizer init selected."""
        import click

        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, tokenizer="unicode61")
        runs: list[subprocess.CompletedProcess[str]] = []
        completed = _run_during_reset_prompt(
            monkeypatch,
            lambda: runs.append(
                _run_mm_subprocess(home, "config", "set", "search.tokenizer", "unicode61")
            ),
        )

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert len(runs) == 1
        assert runs[0].returncode == 0, f"stdout:\n{runs[0].stdout}\nstderr:\n{runs[0].stderr}"
        assert f"{REBUILT} unicode61" in runs[0].stdout
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING in result.output
        assert REBUILT not in result.output
        assert _saved_effective_tokenizer() == "unicode61"
        assert _bm25_hits(QUERY_GATEWAY) == 1
        assert _bm25_hits(QUERY_HEARD) == 0

        plain = " ".join(click.unstyle(result.output).split())
        retry = "mm config set search.tokenizer kiwipiepy"
        assert (
            "Before rebuilding, run 'mm config show' and check that storage.sqlite_path "
            f"still names {store.db}." in plain
        )
        assert f"Then run '{retry}' to rebuild it for the tokenizer this run selected" in plain
        assert _mm("config", "show").exit_code == 0
        rerun = _mm(*retry.split()[1:])
        assert rerun.exit_code == 0, rerun.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)." in rerun.output
        assert _bm25_hits(QUERY_HEARD) == 1

    @pytest.mark.parametrize("change", ["malformed", "deleted", "null_storage", "path_switch"])
    def test_changed_config_rebuilds_neither_database(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        change: str,
    ) -> None:
        """A config.json deleted, malformed or stripped of its storage section
        reads as defaults, and a path switch names another store: each would
        aim a re-read rebuild at the default ``~/.memtomem/memtomem.db``."""
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _minimal_store_with_notes(home)
        # A kiwipiepy-built database at the default path: a unicode61 rebuild
        # would visibly rewrite its terms.
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        default = Store(home, home / ".memtomem" / "memtomem.db")
        default.db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(store.db, default.db)
        default_terms = default.fts_terms()
        assert "게이트웨이 는" in " ".join(default_terms.values())

        assert store.init("--preset", "english").exit_code == 0
        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        assert _mm("config", "set", "search.tokenizer", "unicode61").exit_code == 0
        store_terms = store.fts_terms()

        config_file = home / ".memtomem" / "config.json"

        def _change() -> None:
            if change == "malformed":
                config_file.write_text("{not json", encoding="utf-8")
            elif change == "deleted":
                config_file.unlink()
            else:
                data = json.loads(config_file.read_text(encoding="utf-8"))
                if change == "null_storage":
                    data["storage"] = None
                else:
                    data["storage"]["sqlite_path"] = str(default.db)
                    data["search"]["tokenizer"] = "unicode61"
                config_file.write_text(json.dumps(data), encoding="utf-8")

        completed = _run_during_reset_prompt(monkeypatch, _change)

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING in result.output
        assert REBUILT not in result.output
        assert default.fts_terms() == default_terms
        assert store.fts_terms() == store_terms
        # The retry acts on whatever config.json names now, so the warning has
        # the user check the path, naming init's database, before running it.
        import click

        plain = " ".join(click.unstyle(result.output).split())
        assert f"check that storage.sqlite_path still names {store.db}." in plain
        assert "If config.json was deleted or damaged meanwhile, restore it first" in plain

    def test_unrelated_change_skips_and_the_same_value_retry_rebuilds(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, onnx_extra: None
    ) -> None:
        """An edit to another key also skips the rebuild; the saved tokenizer is
        still the one init selected, so re-setting that same value repairs the
        stale index."""
        import click

        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, tokenizer="unicode61")
        runs: list[subprocess.CompletedProcess[str]] = []
        completed = _run_during_reset_prompt(
            monkeypatch,
            lambda: runs.append(
                _run_mm_subprocess(home, "config", "set", "search.default_top_k", "7")
            ),
        )

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert len(runs) == 1
        assert runs[0].returncode == 0, f"stdout:\n{runs[0].stdout}\nstderr:\n{runs[0].stderr}"
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING in result.output
        assert REBUILT not in result.output
        assert _saved_effective_tokenizer() == "kiwipiepy"
        assert _bm25_hits(QUERY_HEARD) == 0

        plain = " ".join(click.unstyle(result.output).split())
        retry = "mm config set search.tokenizer kiwipiepy"
        assert f"Then run '{retry}'" in plain
        rerun = _mm(*retry.split()[1:])
        assert rerun.exit_code == 0, rerun.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)." in rerun.output
        assert _bm25_hits(QUERY_HEARD) == 1

    @pytest.mark.parametrize("change", ["malformed", "deleted"])
    @pytest.mark.parametrize("built_with", ["kiwipiepy", "unicode61"])
    def test_changed_config_keeps_the_default_database(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        change: str,
        built_with: str,
    ) -> None:
        """Init's database *is* the default path, so a re-read falling back to
        defaults would name the same file: a kiwipiepy index would be rebuilt
        with the default unicode61. Built with unicode61, the rebuild init
        planned (to kiwipiepy) is the one skipped."""
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, home / ".memtomem" / "memtomem.db", tokenizer=built_with)
        store_terms = store.fts_terms()

        config_file = home / ".memtomem" / "config.json"

        def _change() -> None:
            if change == "malformed":
                config_file.write_text("{not json", encoding="utf-8")
            else:
                config_file.unlink()

        completed = _run_during_reset_prompt(monkeypatch, _change)

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert result.exit_code == 0, result.output
        # Nothing to rebuild when init kept the tokenizer, so nothing to report.
        assert (CHANGED_WHILE_WAITING in result.output) == (built_with == "unicode61")
        assert REBUILT not in result.output
        assert store.fts_terms() == store_terms

    @pytest.mark.skipif(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs POSIX permissions that bind the current user",
    )
    def test_unreadable_config_after_prompt_does_not_rebuild(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, onnx_extra: None
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, tokenizer="unicode61")
        store_terms = store.fts_terms()
        config_file = home / ".memtomem" / "config.json"
        real_bytes = []

        def _make_unreadable() -> None:
            real_bytes.append(config_file.read_bytes())
            config_file.chmod(0)

        completed = _run_during_reset_prompt(monkeypatch, _make_unreadable)

        try:
            result = _init_minimal_kiwipiepy(store)
        finally:
            config_file.chmod(0o600)

        assert completed == [True]
        assert config_file.read_bytes() == real_bytes[0]
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING in result.output
        assert REBUILT not in result.output
        assert store.fts_terms() == store_terms

    @pytest.mark.parametrize("content", [b"[]", b"null", b"\xff\xfe{}"])
    def test_non_object_config_keeps_the_summary(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        content: bytes,
    ) -> None:
        """A config.json replaced by a JSON array, ``null`` or bytes that are
        not UTF-8 during the prompt must not crash the completion summary."""
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _onnx_store(home, tokenizer="unicode61")
        store_terms = store.fts_terms()

        config_file = home / ".memtomem" / "config.json"
        completed = _run_during_reset_prompt(monkeypatch, lambda: config_file.write_bytes(content))

        result = _init_minimal_kiwipiepy(store)

        assert completed == [True]
        assert result.exit_code == 0, result.output
        assert result.exception is None
        assert _summary_search_line(result.output) == "Search:     top_k=10, tokenizer=kiwipiepy"
        assert CHANGED_WHILE_WAITING in result.output
        assert REBUILT not in result.output
        assert store.fts_terms() == store_terms


# ---------------------------------------------------------------------------
# 8. Recovery commands when MEMTOMEM_SEARCH__TOKENIZER overrides saved (#4290)
# ---------------------------------------------------------------------------


def _assert_override_note(
    plain_output: str,
    *,
    saved: str,
    effective: str,
    expected_cmd: str,
) -> None:
    normalized = " ".join(plain_output.split())
    assert f"Saved search.tokenizer is {saved}, overridden by effective {effective}." in normalized
    assert f"keeps {saved};" in normalized
    assert f"the override {effective} if still set, otherwise {saved}" in normalized
    assert "korean extra installed" in normalized
    assert expected_cmd in normalized


def _emitted_args(cmd: str) -> list[str]:
    """Arguments after the program name of a command copied from init's output."""
    return shlex.split(cmd)[1:]


class TestTokenizerOverrideRecoveryHints:
    """When ``MEMTOMEM_SEARCH__TOKENIZER`` overrides the saved tokenizer, the
    three recovery messages in ``mm init`` must name the command that keeps
    the saved value and explain that the built index follows whichever value is
    in effect when the command runs (#4290)."""

    def test_fallback_recovery_keeps_saved_tokenizer_under_env_override(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hint 1 (fallback): saved ``unicode61``, ``MEMTOMEM_SEARCH__TOKENIZER=kiwipiepy``,
        ``kiwipiepy`` unavailable."""
        import click

        from memtomem.cli import init_cmd
        from memtomem.storage import fts_tokenizer

        store = _minimal_store_with_notes(home)
        # Switch config.json to a second database so returning to ``store``
        # changes the target database even while the env override is active.
        other = Store(home, home / "data" / "other.db")
        assert other.init("--preset", "minimal").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")

        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_isatty", lambda: True)
            patch.setattr(init_cmd, "_check_extras", lambda _state, _needed: (["korean"], None))
            patch.setattr(init_cmd, "_install_extras", lambda *_a, **_kw: False)
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

            fallback = store.init(
                "--preset",
                "english",
                "--provider",
                "none",
                input=f"{store.memory_dir}\n3\n",
            )

        plain = click.unstyle(fallback.output)
        assert fallback.exit_code == 0, fallback.output
        assert f"warning: FTS index rebuilt with unicode61 ({len(NOTES)} chunks)" in plain
        expected_cmd = "mm config set search.tokenizer unicode61"
        emitted = [
            cmd for cmd in re.findall(r"Run '([^'\n]*)'", plain) if "search.tokenizer" in cmd
        ]
        assert emitted == [expected_cmd]
        assert "config set search.tokenizer kiwipiepy" not in plain
        _assert_override_note(
            plain, saved="unicode61", effective="kiwipiepy", expected_cmd=expected_cmd
        )
        emitted_args = _emitted_args(emitted[0])

        # Simulate installing kiwipiepy.
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)

        # 1) With the override still set: builds kiwipiepy, keeps saved unicode61.
        with_override = _mm(*emitted_args)
        assert with_override.exit_code == 0, with_override.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in with_override.output
        assert store.search_hits(QUERY_HEARD) == 1
        assert "게이트웨이 는" in " ".join(store.fts_terms().values())

        monkeypatch.delenv("MEMTOMEM_SEARCH__TOKENIZER")
        assert _saved_effective_tokenizer() == "unicode61"

        # 2) Without the override: builds unicode61 and keeps saved unicode61.
        without_override = _mm(*emitted_args)
        assert without_override.exit_code == 0, without_override.output
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in without_override.output
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert "게이트웨이 는" not in " ".join(store.fts_terms().values())
        assert _saved_effective_tokenizer() == "unicode61"

    @pytest.mark.parametrize("unchanged_target", [False, True])
    def test_uvx_missing_korean_keeps_saved_tokenizer_under_env_override(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, unchanged_target: bool
    ) -> None:
        """Hint 2 (uvx): saved ``unicode61``, ``MEMTOMEM_SEARCH__TOKENIZER=kiwipiepy``,
        existing database, ``uvx`` origin, and ``korean`` extra missing — both
        when the target changed and when the rebuild-skip check fires."""
        import click

        from memtomem.cli import init_cmd
        from memtomem.cli.init_cmd import RuntimeProfile
        from memtomem.storage import fts_tokenizer

        store = _minimal_store_with_notes(home)
        if not unchanged_target:
            other = Store(home, home / "data" / "other.db")
            assert other.init("--preset", "minimal").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")

        profile = RuntimeProfile(
            cwd_install_type="pypi",
            cwd_install_dir=None,
            runtime_interpreter=Path(sys.executable),
            workspace_venv_path=None,
            mm_binary_origin="uvx",
            runtime_matches_workspace=False,
        )

        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
            patch.setattr(init_cmd, "_isatty", lambda: True)
            patch.setattr(
                init_cmd,
                "_check_extras",
                lambda _state, needed=None: (
                    [x for x in (needed or []) if x == "korean"],
                    None,
                ),
            )
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)

            result = store.init(
                "--preset",
                "english",
                "--provider",
                "none",
                input=f"{store.memory_dir}\n3\n",
            )

        plain = click.unstyle(result.output)
        assert result.exit_code == 0, result.output
        if unchanged_target:
            assert REBUILT not in plain
        expected_cmd = 'uvx --python 3.12 --from "memtomem[all]" memtomem config set search.tokenizer unicode61'
        lines = plain.splitlines()
        hint_rows = [i for i, line in enumerate(lines) if line.startswith("      → ")]
        assert [lines[i] for i in hint_rows] == [f"      → {expected_cmd}"]
        # The override note explains this hint, so it is the line right after it.
        assert lines[hint_rows[0] + 1].startswith(
            "      Saved search.tokenizer is unicode61, overridden by effective kiwipiepy. "
            "The command above keeps unicode61;"
        )
        assert "config set search.tokenizer kiwipiepy" not in plain
        assert '"memtomem[all]" memtomem init' not in plain
        _assert_override_note(
            plain, saved="unicode61", effective="kiwipiepy", expected_cmd=expected_cmd
        )

        # Simulate installing kiwipiepy.
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)

        # Extract the ``config set search.tokenizer <tok>`` subcommand from the hint.
        emitted_cmd = lines[hint_rows[0]].removeprefix("      → ")
        subcommand = shlex.split(emitted_cmd.split(" memtomem ", 1)[1])

        # 1) With the override still set: builds kiwipiepy, keeps saved unicode61.
        with_override = _mm(*subcommand)
        assert with_override.exit_code == 0, with_override.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in with_override.output
        assert store.search_hits(QUERY_HEARD) == 1
        assert "게이트웨이 는" in " ".join(store.fts_terms().values())

        monkeypatch.delenv("MEMTOMEM_SEARCH__TOKENIZER")
        assert _saved_effective_tokenizer() == "unicode61"

        # 2) Without the override: builds unicode61 and keeps saved unicode61.
        without_override = _mm(*subcommand)
        assert without_override.exit_code == 0, without_override.output
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in without_override.output
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert "게이트웨이 는" not in " ".join(store.fts_terms().values())
        assert _saved_effective_tokenizer() == "unicode61"

    @pytest.mark.parametrize(
        ("saved_tok", "env_tok"),
        [
            ("unicode61", "kiwipiepy"),
            ("kiwipiepy", "unicode61"),
        ],
    )
    def test_dimension_mismatch_step2_keeps_saved_tokenizer_under_env_override(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        saved_tok: str,
        env_tok: str,
    ) -> None:
        """Step 3 (dimension mismatch): both override directions, with a changed
        target. Step 1 (``embedding-reset --mode apply-current``) must run first,
        then step 2 keeps the saved choice and builds whichever tokenizer is in
        effect when it runs."""
        import click

        store = _minimal_store_with_notes(home)
        if saved_tok == "kiwipiepy":
            # Seed the database with kiwipiepy terms before switching config to
            # another path, so returning to ``store`` is a changed target.
            assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        other = Store(home, home / "data" / "other.db")
        assert other.init("--preset", "minimal").exit_code == 0

        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", env_tok)
        preset = "english" if saved_tok == "unicode61" else "korean"
        result = store.init("--preset", preset)

        plain = click.unstyle(result.output)
        assert result.exit_code == 0, result.output
        assert PENDING in plain
        step1_cmd = "mm embedding-reset --mode apply-current"
        step2_cmd = f"mm config set search.tokenizer {saved_tok}"
        # Whole numbered lines of the reset recovery, so a malformed command fails.
        steps = [
            line.strip()
            for line in plain.splitlines()
            if re.match(r"\s+[12]\. ", line)
            and ("embedding-reset" in line or "search.tokenizer" in line)
        ]
        assert steps == [f"1. {step1_cmd}", f"2. {step2_cmd}"]
        step1_args = _emitted_args(steps[0].removeprefix("1. "))
        step2_args = _emitted_args(steps[1].removeprefix("2. "))
        _assert_override_note(plain, saved=saved_tok, effective=env_tok, expected_cmd=step2_cmd)

        # Before step 1: the store refuses the tokenizer rebuild.
        refused = _mm(*step2_args)
        assert refused.exit_code == 1

        # Step 1 resolves the embedding dimension mismatch.
        reset = _mm(*step1_args, "--yes")
        assert reset.exit_code == 0, reset.output

        # 1) Step 2 with the override still set: builds env_tok, keeps saved_tok.
        with_override = _mm(*step2_args)
        assert with_override.exit_code == 0, with_override.output
        assert f"{REBUILT} {env_tok} ({len(NOTES)} chunks)" in with_override.output
        if env_tok == "kiwipiepy":
            assert _bm25_hits(QUERY_HEARD) == 1
            assert "게이트웨이 는" in " ".join(store.fts_terms().values())
        else:
            assert _bm25_hits(QUERY_GATEWAY) == 1
            assert "게이트웨이 는" not in " ".join(store.fts_terms().values())

        monkeypatch.delenv("MEMTOMEM_SEARCH__TOKENIZER")
        assert _saved_effective_tokenizer() == saved_tok

        # 2) Step 2 without the override: builds saved_tok and keeps saved_tok.
        without_override = _mm(*step2_args)
        assert without_override.exit_code == 0, without_override.output
        assert f"{REBUILT} {saved_tok} ({len(NOTES)} chunks)" in without_override.output
        if saved_tok == "kiwipiepy":
            assert _bm25_hits(QUERY_HEARD) == 1
            assert "게이트웨이 는" in " ".join(store.fts_terms().values())
        else:
            assert _bm25_hits(QUERY_GATEWAY) == 1
            assert "게이트웨이 는" not in " ".join(store.fts_terms().values())
        assert _saved_effective_tokenizer() == saved_tok

    @pytest.mark.parametrize("unchanged_target", [False, True])
    def test_uvx_missing_korean_falls_back_to_reinstall_when_config_changes_during_prompt(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        unchanged_target: bool,
    ) -> None:
        """If another process changes config.json while init waits at the reset
        prompt, the uvx missing-korean hint must not emit ``config set
        search.tokenizer <wizard selection>`` (which would overwrite the
        concurrent edit), and must fall back to the plain reinstall hint (#4305)."""
        import click

        from memtomem.cli import init_cmd
        from memtomem.cli.init_cmd import RuntimeProfile
        from memtomem.storage import fts_tokenizer

        store = _onnx_store(home, tokenizer="unicode61")
        if not unchanged_target:
            other = Store(home, home / "data" / "other.db")
            assert other.init("--preset", "minimal").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")

        profile = RuntimeProfile(
            cwd_install_type="pypi",
            cwd_install_dir=None,
            runtime_interpreter=Path(sys.executable),
            workspace_venv_path=None,
            mm_binary_origin="uvx",
            runtime_matches_workspace=False,
        )

        runs: list[subprocess.CompletedProcess[str]] = []
        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
            patch.setattr(init_cmd, "_isatty", lambda: True)
            patch.setattr(
                init_cmd,
                "_check_extras",
                lambda _state, needed=None: (
                    [x for x in (needed or []) if x == "korean"],
                    None,
                ),
            )
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
            completed = _run_during_reset_prompt(
                patch,
                lambda: runs.append(
                    _run_mm_subprocess(
                        home,
                        "config",
                        "set",
                        "search.tokenizer",
                        "kiwipiepy",
                        unset_env=("MEMTOMEM_SEARCH__TOKENIZER",),
                    )
                ),
            )

            result = store.init(
                "--preset",
                "minimal",
                input=f"{store.memory_dir}\n3\nn\n",
            )

        plain = click.unstyle(result.output)
        assert completed == [True]
        assert len(runs) == 1
        assert runs[0].returncode == 0, f"stdout:\n{runs[0].stdout}\nstderr:\n{runs[0].stderr}"
        assert result.exit_code == 0, result.output
        assert (CHANGED_WHILE_WAITING in plain) is (not unchanged_target)
        monkeypatch.delenv("MEMTOMEM_SEARCH__TOKENIZER")
        assert _saved_effective_tokenizer() == "kiwipiepy"
        expected_cmd = 'uvx --python 3.12 --from "memtomem[all]" memtomem init'
        hint_rows = [line for line in plain.splitlines() if line.startswith("      → ")]
        assert hint_rows == [f"      → {expected_cmd}"]
        assert "config set search.tokenizer" not in "\n".join(hint_rows)
        assert "The command above keeps" not in plain
        assert "Saved search.tokenizer is" not in plain

    @pytest.mark.skipif(
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="needs POSIX permissions that bind the current user",
    )
    def test_uvx_missing_korean_falls_back_to_reinstall_when_config_unreadable_during_prompt(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
    ) -> None:
        """If config.json becomes unreadable during the reset prompt, the uvx
        missing-korean hint also falls back to the plain reinstall hint (#4305)."""
        import click

        from memtomem.cli import init_cmd
        from memtomem.cli.init_cmd import RuntimeProfile
        from memtomem.storage import fts_tokenizer

        store = _onnx_store(home, tokenizer="unicode61")
        other = Store(home, home / "data" / "other.db")
        assert other.init("--preset", "minimal").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")

        profile = RuntimeProfile(
            cwd_install_type="pypi",
            cwd_install_dir=None,
            runtime_interpreter=Path(sys.executable),
            workspace_venv_path=None,
            mm_binary_origin="uvx",
            runtime_matches_workspace=False,
        )
        config_file = home / ".memtomem" / "config.json"

        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
            patch.setattr(init_cmd, "_isatty", lambda: True)
            patch.setattr(
                init_cmd,
                "_check_extras",
                lambda _state, needed=None: (
                    [x for x in (needed or []) if x == "korean"],
                    None,
                ),
            )
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
            completed = _run_during_reset_prompt(patch, lambda: config_file.chmod(0))

            try:
                result = store.init(
                    "--preset",
                    "minimal",
                    "--tokenizer",
                    "kiwipiepy",
                    input=f"{store.memory_dir}\n3\nn\n",
                )
            finally:
                config_file.chmod(0o600)

        plain = click.unstyle(result.output)
        assert completed == [True]
        assert result.exit_code == 0, result.output
        assert CHANGED_WHILE_WAITING in plain
        expected_cmd = 'uvx --python 3.12 --from "memtomem[all]" memtomem init'
        hint_rows = [line for line in plain.splitlines() if line.startswith("      → ")]
        assert hint_rows == [f"      → {expected_cmd}"]
        assert "config set search.tokenizer" not in "\n".join(hint_rows)


# ---------------------------------------------------------------------------
# 9. config.json missing or unreadable right after init's save (#4315)
# ---------------------------------------------------------------------------


def _run_before_reconcile(monkeypatch: pytest.MonkeyPatch, action) -> list[bool]:
    """Run ``action`` right after ``_write_config_and_summary`` saves config.json
    and before ``_reconcile_indexes`` takes its first snapshot."""
    from memtomem.cli import init_cmd

    real_reconcile = init_cmd._reconcile_indexes
    ran: list[bool] = []

    def _wrapped(state: dict, before: tuple[str, str] | None) -> None:
        action()
        ran.append(True)
        return real_reconcile(state, before)

    monkeypatch.setattr(init_cmd, "_reconcile_indexes", _wrapped)
    return ran


def _break_config(config_file: Path, mode: str) -> None:
    if mode == "deleted":
        config_file.unlink()
    elif mode == "unreadable":
        config_file.chmod(0)
    else:
        raise ValueError(f"unexpected mode: {mode!r}")


def _skip_if_unreadable_unsupported(mode: str) -> None:
    if mode == "unreadable" and (
        sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0)
    ):
        pytest.skip("needs POSIX permissions that bind the current user")


MISSING_OR_UNREADABLE = "config.json is missing or unreadable after init saved it"


class TestConfigMissingOrUnreadableBeforeReconcile:
    """When another process deletes or chmods config.json in the window between
    ``mm init`` saving it and ``_reconcile_indexes`` reading its first snapshot,
    reconcile must not fall back to the default database (#4315)."""

    @pytest.mark.parametrize("mode", ["deleted", "unreadable"])
    def test_uvx_missing_korean_falls_back_to_reinstall(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        """Populated default database + ``MEMTOMEM_SEARCH__TOKENIZER`` set under
        ``uvx``: ``config_before == config_after == None`` (or ``_UNREADABLE``)
        must not emit ``config set search.tokenizer``."""
        import click

        from memtomem.cli import init_cmd
        from memtomem.cli.init_cmd import RuntimeProfile
        from memtomem.storage import fts_tokenizer

        _skip_if_unreadable_unsupported(mode)
        default = _minimal_store_with_notes(home, home / ".memtomem" / "memtomem.db")
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        default_terms = default.fts_terms()
        assert "게이트웨이 는" in " ".join(default_terms.values())

        custom = Store(home, home / "data" / "custom.db")
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")

        profile = RuntimeProfile(
            cwd_install_type="pypi",
            cwd_install_dir=None,
            runtime_interpreter=Path(sys.executable),
            workspace_venv_path=None,
            mm_binary_origin="uvx",
            runtime_matches_workspace=False,
        )
        config_file = home / ".memtomem" / "config.json"

        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_runtime_profile", lambda: profile)
            patch.setattr(
                init_cmd,
                "_check_extras",
                lambda _state, needed=None: (
                    [x for x in (needed or []) if x == "korean"],
                    None,
                ),
            )
            patch.setitem(sys.modules, "kiwipiepy", None)
            patch.setattr(fts_tokenizer, "_kiwi_instance", None)
            patch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
            ran = _run_before_reconcile(patch, lambda: _break_config(config_file, mode))
            try:
                result = custom.init("--preset", "minimal", "--tokenizer", "unicode61")
            finally:
                if config_file.exists():
                    config_file.chmod(0o600)

        plain = click.unstyle(result.output)
        assert ran == [True]
        assert result.exit_code == 0, result.output
        assert default.fts_terms() == default_terms
        expected_cmd = 'uvx --python 3.12 --from "memtomem[all]" memtomem init --non-interactive <same options>'
        hint_rows = [line for line in plain.splitlines() if line.startswith("      → ")]
        assert hint_rows == [f"      → {expected_cmd}"]
        assert "config set search.tokenizer" not in "\n".join(hint_rows)

    @pytest.mark.parametrize("mode", ["deleted", "unreadable"])
    @pytest.mark.parametrize(
        "scenario",
        ["default_absent", "default_populated", "before_matches_fallback"],
    )
    def test_recovery_warning_names_saved_db_and_skips_fallback_early_returns(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
        scenario: str,
    ) -> None:
        """All three fallback traps on a missing/unreadable first read:
        1) default DB absent must not suppress the warning for ``state["db_path"]``;
        2) populated default DB must not be named in the warning or rebuilt;
        3) ``before`` equal to ``(default_db, fallback_tokenizer)`` must not
           suppress the warning when init saved a different ``state["db_path"]``."""
        import click

        _skip_if_unreadable_unsupported(mode)
        default_path = home / ".memtomem" / "memtomem.db"
        custom = _minimal_store_with_notes(home, home / "data" / "custom.db")
        custom_terms = custom.fts_terms()

        default_store: Store | None = None
        default_terms: dict[int, str] | None = None
        if scenario in ("default_populated", "before_matches_fallback"):
            default_store = Store(home, default_path)
            default_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(custom.db, default_path)
            if scenario == "default_populated":
                # Keep config pointing at custom after seeding default_store.
                assert (
                    default_store.init("--preset", "minimal", "--tokenizer", "kiwipiepy").exit_code
                    == 0
                )
                default_terms = default_store.fts_terms()
                assert custom.init("--preset", "minimal", "--tokenizer", "unicode61").exit_code == 0
            else:
                # Active config before this init points at default_path with unicode61
                # — identical to the fallback config.
                assert (
                    default_store.init("--preset", "minimal", "--tokenizer", "unicode61").exit_code
                    == 0
                )
                default_terms = default_store.fts_terms()
        else:
            assert not default_path.exists()

        config_file = home / ".memtomem" / "config.json"
        with monkeypatch.context() as patch:
            ran = _run_before_reconcile(patch, lambda: _break_config(config_file, mode))
            seeds: list[list[Path]] = []
            patch.setattr(
                "memtomem.cli.init_cmd._maybe_seed_initial_index",
                lambda paths, _state: seeds.append(paths) or False,
            )
            try:
                result = custom.init("--preset", "minimal", "--tokenizer", "kiwipiepy")
            finally:
                if config_file.exists():
                    config_file.chmod(0o600)

        plain = " ".join(click.unstyle(result.output).split())
        assert ran == [True]
        assert result.exit_code == 0, result.output
        assert MISSING_OR_UNREADABLE in plain
        assert PENDING in plain
        assert REBUILT not in plain
        assert "(saved; active database could not be verified)" in plain
        assert seeds == []
        assert "mm index" not in plain
        assert "The active database differs from the saved path" not in plain
        assert f"storage.sqlite_path set to {custom.db}." in plain
        assert str(default_path) not in plain
        assert custom.fts_terms() == custom_terms
        if default_store is not None and default_terms is not None:
            assert default_store.fts_terms() == default_terms

    @pytest.mark.parametrize("mode", ["deleted", "unreadable"])
    @pytest.mark.parametrize("use_default_db", [False, True])
    def test_skips_vector_reset_prompt_when_config_missing_or_unreadable(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        onnx_extra: None,
        mode: str,
        use_default_db: bool,
    ) -> None:
        """With an embedding mismatch on the saved DB, a missing/unreadable first
        read must skip ``_maybe_offer_embedding_reset`` rather than prompting or
        deciding against the tolerant fallback config."""
        import click

        _skip_if_unreadable_unsupported(mode)
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        target_db = (
            (home / ".memtomem" / "memtomem.db")
            if use_default_db
            else (home / "data" / "custom.db")
        )
        store = _onnx_store(home, target_db, tokenizer="unicode61")
        config_file = home / ".memtomem" / "config.json"

        def _forbid_reset_prompt(text: str, *args, **kwargs):
            if "vector index now?" in text:
                raise AssertionError(
                    "vector-reset prompt must not open when config.json is missing/unreadable"
                )
            return False

        with monkeypatch.context() as patch:
            patch.setattr(click, "confirm", _forbid_reset_prompt)
            ran = _run_before_reconcile(patch, lambda: _break_config(config_file, mode))
            try:
                result = store.init(
                    "--preset",
                    "minimal",
                    "--tokenizer",
                    "kiwipiepy",
                    input=f"{store.memory_dir}\n3\n",
                )
            finally:
                if config_file.exists():
                    config_file.chmod(0o600)

        plain = " ".join(click.unstyle(result.output).split())
        assert ran == [True]
        assert result.exit_code == 0, result.output
        assert store.stored_dimension() == 384
        assert "The active database differs from the saved path" not in plain
        assert PENDING in plain
        assert f"storage.sqlite_path set to {store.db}." in plain

    @pytest.mark.parametrize("mode", ["deleted", "unreadable"])
    def test_unchanged_fts_target_warns_without_claiming_fts_was_skipped(
        self,
        home: Path,
        monkeypatch: pytest.MonkeyPatch,
        mode: str,
    ) -> None:
        """When ``before == (saved_db, state['tokenizer'])`` and config.json is
        missing/unreadable before the first snapshot, warn to check ``saved_db``
        and the store without falsely claiming an FTS rebuild was skipped."""
        import click

        _skip_if_unreadable_unsupported(mode)
        store = _minimal_store_with_notes(home, home / "data" / "custom.db")
        config_file = home / ".memtomem" / "config.json"

        with monkeypatch.context() as patch:
            ran = _run_before_reconcile(patch, lambda: _break_config(config_file, mode))
            try:
                result = store.init("--preset", "minimal")
            finally:
                if config_file.exists():
                    config_file.chmod(0o600)

        plain = " ".join(click.unstyle(result.output).split())
        assert ran == [True]
        assert result.exit_code == 0, result.output
        assert MISSING_OR_UNREADABLE in plain
        assert PENDING not in plain
        assert f"storage.sqlite_path set to {store.db}." in plain
        # The status command opens the store config.json names, so it must not
        # be offered on its own while the file is still missing.
        assert "Run '" not in plain.split("Summary")[0].split(MISSING_OR_UNREADABLE)[1]

    def test_printed_steps_rebuild_a_store_that_also_needs_a_reset(
        self, home: Path, onnx_extra: None
    ) -> None:
        """Minimal to Korean: the rebuild fails until the reset is done, so the
        status command has to come before it."""
        store = _minimal_store_with_notes(home, home / "data" / "custom.db")
        config_file = home / ".memtomem" / "config.json"
        saved: list[bytes] = []

        def _delete() -> None:
            saved.append(config_file.read_bytes())
            config_file.unlink()

        with pytest.MonkeyPatch.context() as patch:
            _run_before_reconcile(patch, _delete)
            result = store.init("--preset", "korean")

        assert result.exit_code == 0, result.output
        advice = next(ln for ln in result.output.splitlines() if "config show' first" in ln)
        commands = [shlex.split(cmd) for cmd in re.findall(r"'([^']+)'", advice)]
        shown, status, rebuild = (cmd[cmd.index("mm") + 1 :] for cmd in commands)
        assert shown == ["config", "show"]
        config_file.write_bytes(saved[0])
        assert "Mismatch detected!" in _mm(*status).output
        assert _mm("embedding-reset", "--mode", "apply-current", "--yes").exit_code == 0
        assert _bm25_hits(QUERY_HEARD) == 0
        assert _mm(*rebuild).exit_code == 0
        assert _bm25_hits(QUERY_HEARD) == 1

    @pytest.mark.parametrize("target", [":memory:", "~zz-no-such-user/memtomem.db"])
    def test_a_target_that_is_no_usable_file_is_named_as_typed(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, target: str
    ) -> None:
        """An absolute ``<cwd>/:memory:`` would turn the in-memory store into a file."""
        if target.startswith("~"):
            # ``ntpath`` guesses a sibling of the current home instead of failing.
            real_expanduser = Path.expanduser

            def _expanduser(self: Path) -> Path:
                if str(self).startswith("~zz-no-such-user"):
                    raise RuntimeError("Could not determine home directory.")
                return real_expanduser(self)

            monkeypatch.setattr(Path, "expanduser", _expanduser)
        store = Store(home)
        store.db = target  # type: ignore[assignment]
        config_file = home / ".memtomem" / "config.json"
        _run_before_reconcile(monkeypatch, config_file.unlink)

        result = store.init("--preset", "minimal")

        assert result.exit_code == 0, result.output
        assert MISSING_OR_UNREADABLE in result.output
        assert f"storage.sqlite_path set to {target}." in result.output
        assert PENDING not in result.output


# ---------------------------------------------------------------------------
# Unchanged settings: the store's record decides (#3404)
# ---------------------------------------------------------------------------


def _kiwi_recorded() -> str:
    """How the installed kiwipiepy is recorded: with its minor version (#4602)."""
    major, minor = version("kiwipiepy").split(".")[:2]
    return f"kiwipiepy {major}.{minor}"


class TestAnotherKiwiVersion:
    """The same tokenizer by name, and an index another minor version wrote (#4602)."""

    @staticmethod
    def _korean_store(home: Path, record: str | None) -> Store:
        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        store.set_record(record)
        return store

    def test_an_index_of_another_minor_version_is_rebuilt_once(self, home: Path) -> None:
        store = self._korean_store(home, "kiwipiepy 0.1")

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        said = f"written with kiwipiepy 0.1; search uses {_kiwi_recorded()}."
        assert said in result.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in result.output
        assert store.record() == _kiwi_recorded()

        again = store.init("--preset", "korean", "--provider", "none")
        assert again.exit_code == 0, again.output
        assert "index was" not in again.output
        assert store.record() == _kiwi_recorded()

    def test_a_kiwi_that_fails_to_import_is_reported_for_another_version(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from memtomem.storage import fts_tokenizer

        store = self._korean_store(home, "kiwipiepy 0.1")
        before = store.fts_terms()
        package = tmp_path / "broken" / "kiwipiepy"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("raise ImportError('broken')\n", encoding="utf-8")
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        monkeypatch.delitem(sys.modules, "kiwipiepy", raising=False)
        monkeypatch.syspath_prepend(str(package.parent))

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert "written with kiwipiepy 0.1, and kiwipiepy cannot be loaded" in " ".join(
            result.output.split()
        )
        assert (store.fts_terms(), store.record()) == (before, "kiwipiepy 0.1")

    @pytest.mark.parametrize("record", [None, "kiwipiepy", "kiwipiepy 0.1.2", "mixed"])
    def test_an_index_of_an_unknown_version_is_left_alone(
        self, home: Path, record: str | None
    ) -> None:
        if record == "mixed":
            record = f"kiwipiepy,{_kiwi_recorded()}"
        store = self._korean_store(home, record)

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert "index was" not in result.output
        assert REBUILT not in result.output
        assert store.record() == record

    @pytest.mark.parametrize(("loaded", "rebuilds"), [("0.7.9", False), ("0.8.0", True)])
    def test_the_loaded_version_decides_not_the_installed_one(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, loaded: str, rebuilds: bool
    ) -> None:
        import kiwipiepy

        from memtomem.storage import fts_tokenizer

        store = self._korean_store(home, "kiwipiepy 0.7")
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_version", None)
        monkeypatch.setattr(kiwipiepy, "__version__", loaded)

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert (REBUILT in result.output) is rebuilds
        assert store.record() == f"kiwipiepy {loaded[:3]}"


class TestKnownMismatchIsRepaired:
    """The run changes neither the database nor the tokenizer, so before the
    record nothing told init that the index was stale."""

    @staticmethod
    def _stale_store(home: Path) -> Store:
        """``unicode61`` is saved, the index and its record are kiwipiepy's."""
        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        path = home / ".memtomem" / "config.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["search"]["tokenizer"] = "unicode61"
        path.write_text(json.dumps(data), encoding="utf-8")
        assert store.record() == _kiwi_recorded()
        assert store.search_hits(QUERY_GATEWAY) == 0
        return store

    def test_it_is_rebuilt_once(self, home: Path) -> None:
        store = self._stale_store(home)

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert f"written with {_kiwi_recorded()}; search uses unicode61." in result.output
        assert f"{REBUILT} unicode61 ({len(NOTES)} chunks)" in result.output
        assert store.search_hits(QUERY_GATEWAY) == 1
        assert store.record() == "unicode61"

        again = store.init("--preset", "english", "--provider", "none")
        assert again.exit_code == 0, again.output
        assert REBUILT not in again.output

    def test_a_mixed_index_is_rebuilt(self, home: Path) -> None:
        store = self._stale_store(home)
        added = _mm("add", "새 게이트웨이는 내일 엽니다.", "--json")
        assert added.exit_code == 0, added.output
        assert store.record() == f"{_kiwi_recorded()},unicode61"
        # Only the note written with the tokenizer that searches.
        assert store.search_hits(QUERY_GATEWAY) == 1

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        written = f"written with {_kiwi_recorded()} and unicode61; search uses unicode61."
        assert written in result.output
        assert store.record() == "unicode61"
        assert store.search_hits(QUERY_GATEWAY) == 2

    def test_a_failed_rebuild_is_retried_by_the_next_run(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.errors import StorageError
        from memtomem.storage.sqlite_backend import SqliteBackend

        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0

        async def _failing_rebuild(self, **kwargs):
            raise StorageError("simulated rebuild failure")

        with monkeypatch.context() as patch:
            patch.setattr(SqliteBackend, "rebuild_fts", _failing_rebuild)
            assert store.init("--preset", "english", "--provider", "none").exit_code == 1
        assert store.config_tokenizer() == "unicode61"

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert store.search_hits(QUERY_GATEWAY) == 1

    def test_a_repair_that_fails_ends_init_and_is_retried(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.errors import StorageError
        from memtomem.storage.sqlite_backend import SqliteBackend

        store = self._stale_store(home)
        before = store.fts_terms()

        async def _failing_rebuild(self, **kwargs):
            raise StorageError("simulated rebuild failure")

        with monkeypatch.context() as patch:
            patch.setattr(SqliteBackend, "rebuild_fts", _failing_rebuild)
            failed = store.init("--preset", "english", "--provider", "none")
        assert failed.exit_code == 1
        assert "simulated rebuild failure" in failed.output
        assert (store.fts_terms(), store.record()) == (before, _kiwi_recorded())

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert store.record() == "unicode61"

    def test_the_effective_tokenizer_decides_under_an_environment_override(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "unicode61")

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert store.config_tokenizer() == "kiwipiepy"
        assert store.record() == "unicode61"
        assert store.search_hits(QUERY_GATEWAY) == 1

    @pytest.mark.parametrize("broken", ["missing", "fails-to-import", "fails-to-load"])
    def test_kiwi_that_cannot_be_loaded_leaves_the_index_alone(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
    ) -> None:
        """A rebuild would replace kiwipiepy rows with fallback rows."""
        from memtomem.storage import fts_tokenizer

        store = _minimal_store_with_notes(home)
        assert _mm("config", "set", "search.tokenizer", "kiwipiepy").exit_code == 0
        store.set_record("kiwipiepy,unicode61")
        before = store.fts_terms()
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", None)
        monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", False)
        if broken == "missing":
            monkeypatch.setitem(sys.modules, "kiwipiepy", None)
            # A scripted run refuses a missing extra earlier; the wizard goes on.
            monkeypatch.setattr(
                "memtomem.cli.init_cmd._check_extras", lambda *_a, **_kw: ([], None)
            )
        else:
            package = tmp_path / "broken" / "kiwipiepy"
            package.mkdir(parents=True)
            (package / "__init__.py").write_text(
                "raise ImportError('broken wheel')\n"
                if broken == "fails-to-import"
                else "def Kiwi():\n    raise OSError('the model file is missing')\n",
                encoding="utf-8",
            )
            monkeypatch.delitem(sys.modules, "kiwipiepy", raising=False)
            monkeypatch.syspath_prepend(str(package.parent))
            assert importlib.util.find_spec("kiwipiepy") is not None

        result = store.init("--preset", "korean", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert PENDING in result.output
        assert "kiwipiepy cannot be loaded here" in result.output
        assert "Run init again once it can." in result.output
        assert REBUILT not in result.output
        assert store.fts_terms() == before

    def test_the_advice_works_and_keeps_the_saved_tokenizer(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Also with the same value in the environment, where ``mm config set``
        would drop the saved one."""
        from memtomem.cli import init_cmd

        store = _minimal_store_with_notes(home)
        assert store.init("--preset", "korean", "--provider", "none").exit_code == 0
        store.set_record("unicode61")
        monkeypatch.setenv("MEMTOMEM_SEARCH__TOKENIZER", "kiwipiepy")
        with monkeypatch.context() as patch:
            patch.setattr(init_cmd, "_tokenizer_loads", lambda _name: False)
            first = store.init("--preset", "korean", "--provider", "none")
        assert "Run init again once it can." in first.output

        again = store.init("--preset", "korean", "--provider", "none")

        assert again.exit_code == 0, again.output
        assert f"{REBUILT} kiwipiepy ({len(NOTES)} chunks)" in again.output
        assert store.config_tokenizer() == "kiwipiepy"

    def test_an_emptied_store_is_not_rebuilt_for_its_old_record(self, home: Path) -> None:
        store = self._stale_store(home)
        with closing(sqlite3.connect(store.db)) as conn:
            conn.execute("DELETE FROM chunks_fts")
            conn.commit()

        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert REBUILT not in result.output

    @pytest.mark.parametrize("step", ["_recorded_fts_tokenizers", "_tokenizer_loads"])
    def test_a_config_change_meanwhile_still_blocks_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch, step: str
    ) -> None:
        """The change lands while the record is read, or while Kiwi loads."""
        from memtomem.cli import init_cmd

        store = self._stale_store(home)
        before = store.fts_terms()
        real = getattr(init_cmd, step)
        ran: list[object] = []

        def _changed_meanwhile(arg: object) -> object:
            answer = real(arg)
            path = home / ".memtomem" / "config.json"
            path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
            ran.append(answer)
            return answer

        monkeypatch.setattr(init_cmd, step, _changed_meanwhile)
        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert len(ran) == 1
        assert REBUILT not in result.output
        assert PENDING not in result.output
        assert store.fts_terms() == before

    def test_a_reset_check_that_failed_still_blocks_it(
        self, home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.cli import init_cmd

        store = self._stale_store(home)
        before = store.fts_terms()

        def _lost(state: dict, *, interactive: bool) -> None:
            state["_active_db_status"] = init_cmd._ActiveDbStatus("unverified", store.db, None)

        def _not_read(_db_path: Path) -> None:
            raise AssertionError("the record of an unverified database was read")

        monkeypatch.setattr(init_cmd, "_maybe_offer_embedding_reset", _lost)
        monkeypatch.setattr(init_cmd, "_recorded_fts_tokenizers", _not_read)
        result = store.init("--preset", "english", "--provider", "none")

        assert result.exit_code == 0, result.output
        assert REBUILT not in result.output
        assert PENDING not in result.output
        assert store.fts_terms() == before


# Characters that a URI built by hand would cut the path at or decode.
_AWKWARD_NAME = "s#1 %20.db"


@pytest.mark.parametrize("content", [None, b"not a database"], ids=["missing", "not-a-database"])
def test_a_record_that_cannot_be_read_is_unknown_and_nothing_is_created(
    tmp_path: Path, content: bytes | None
) -> None:
    from memtomem.cli.init_cmd import _recorded_fts_tokenizers

    db = tmp_path / _AWKWARD_NAME
    if content is not None:
        db.write_bytes(content)
    before = sorted(tmp_path.iterdir())
    assert _recorded_fts_tokenizers(db) is None
    assert sorted(tmp_path.iterdir()) == before


def test_the_record_is_read_without_write_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.cli.init_cmd import _recorded_fts_tokenizers
    from memtomem.storage import fts_tokenizer_record

    db = tmp_path / _AWKWARD_NAME
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.commit()
    refused: list[str] = []

    def _write(conn: sqlite3.Connection) -> frozenset[str]:
        with pytest.raises(sqlite3.OperationalError) as error:
            conn.execute("INSERT INTO t VALUES (1)")
        refused.append(str(error.value))
        return frozenset({"unicode61"})

    monkeypatch.setattr(fts_tokenizer_record, "read_fts_tokenizers", _write)
    assert _recorded_fts_tokenizers(db) == {"unicode61"}
    assert refused == ["attempt to write a readonly database"]


def test_the_record_is_read_while_a_server_holds_the_store_open(tmp_path: Path) -> None:
    from memtomem.cli.init_cmd import _recorded_fts_tokenizers

    db = tmp_path / _AWKWARD_NAME
    with closing(sqlite3.connect(db)) as server:
        assert server.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        server.execute("CREATE TABLE _memtomem_meta (key TEXT PRIMARY KEY, value TEXT)")
        server.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file)")
        server.execute("INSERT INTO chunks_fts VALUES ('harbour', 'a')")
        server.execute("INSERT INTO _memtomem_meta VALUES ('fts_tokenizers', 'kiwipiepy')")
        server.commit()
        # Committed to the log, not yet to the file.
        assert Path(f"{db}-wal").stat().st_size > 0
        assert _recorded_fts_tokenizers(db) == {"kiwipiepy"}
