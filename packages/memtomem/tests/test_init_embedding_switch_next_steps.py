"""``mm init`` ends with commands that work after an embedding switch (#3932).

Re-running ``mm init`` over a store whose recorded embedding differs from the
new config reports the mismatch, but its "Next steps" used to end with a plain
``mm index <memory dir>``. That command exits non-zero while the reset is
pending, and after an accepted reset it matches the surviving chunks by content
hash and writes no vectors.

The end-to-end cases copy the commands out of the printed rows and run them
through the real CLI group against a temporary HOME and a real SQLite file. No
model is built: dense runs use an offline embedder with BGE-M3's dimension,
because the E5 profile's chunk tokenizer is a pinned Hub download.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import click
import pytest

from .test_init_cmd import _make_init_state, _make_test_profile
from .test_init_fts_tokenizer_rebuild import (
    NOTES,
    Store,
    _emitted_args,
    _minimal_store_with_notes,
    _mm,
    _seed_notes,
    home as home,
    onnx_extra as onnx_extra,
)

SEARCH_ROW = "mm search 'your first query'"
WEB_ROW = "mm web  (browse & manage your memories)"
STOP_FIRST = "stop mm web, the MCP server and any running mm index first"
RESET_ROW = (
    f"mm embedding-reset --mode apply-current  (finishes the embedding switch; {STOP_FIRST})"
)
POINTER_ROW = f'Run the two commands listed above under "Run in order"  ({STOP_FIRST})'
REPEAT = "repeat for each of the 3 memory_dirs, listed by 'mm config show'"
REEMBEDS = "re-embeds what was indexed from this directory"
OTHER_PATHS = "repeat it for any other path you indexed"
PLAIN_WRITES_NOTHING = "a plain index writes no vectors for it"
DENSE = ("--provider", "onnx", "--model", "bge-m3")


def _next_step_rows(output: str) -> list[str]:
    """The numbered rows under "Next steps:", in order, without their numbers."""
    tail = click.unstyle(output).split("  Next steps:\n", 1)[1]
    rows: list[str] = []
    for line in tail.splitlines():
        match = re.fullmatch(r"    (\d+)\. (.+)", line)
        if match is None:
            break
        assert int(match.group(1)) == len(rows) + 1, tail
        rows.append(match.group(2))
    return rows


def _command(row: str, path: Path | None = None) -> list[str]:
    """The arguments of the command a row prints, without its trailing note.

    With *path*, the command must end with that path as printed by ``str``,
    and it is passed on whole: ``shlex`` would eat a Windows path's separators.
    """
    text = row.split("  (", 1)[0]
    if path is None:
        return _emitted_args(text)
    assert text.endswith(f" {path}"), text
    return [*_emitted_args(text.removesuffix(f" {path}")), str(path)]


def _store_state() -> tuple[dict | None, dict]:
    """(embedding mismatch, dense coverage) as the next open of the store sees them."""
    from memtomem.cli.config_cmd import _fresh_effective_config
    from memtomem.config import embedding_policy_fingerprint
    from memtomem.storage.sqlite_backend import SqliteBackend

    cfg = _fresh_effective_config()
    storage = SqliteBackend(
        cfg.storage,
        dimension=cfg.embedding.dimension,
        embedding_provider=cfg.embedding.provider,
        embedding_model=cfg.embedding.model,
        embedding_policy_fingerprint=embedding_policy_fingerprint(cfg.embedding),
        embedding_max_sequence_tokens=cfg.embedding.max_sequence_tokens,
        strict_dim_check=False,
        fts_tokenizer=cfg.search.tokenizer,
    )

    async def _open() -> tuple[dict | None, dict]:
        await storage.initialize()
        try:
            return storage.embedding_mismatch, await storage.get_dense_coverage()
        finally:
            await storage.close()

    return asyncio.run(_open())


@pytest.fixture
def offline_embedder(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Dense configs embed with constant BGE-M3-sized vectors; ``none`` stays real."""
    from memtomem.embedding.factory import create_embedder as real_create_embedder
    from memtomem.runtime import components

    class _Offline:
        dimension = 1024
        model_name = "bge-m3"

        async def embed_texts(self, texts, **_kwargs):
            return [[0.02] * 1024 for _ in texts]

        async def embed_query(self, query: str):
            return [0.02] * 1024

        async def close(self) -> None:
            pass

    def _create(embedding_config):
        if embedding_config.provider == "none":
            return real_create_embedder(embedding_config)
        return _Offline()

    monkeypatch.setattr(components, "create_embedder", _create)


@pytest.fixture
def seed_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[Path]]:
    """Calls to the wizard's seed offer; the offer itself answers "not seeded".

    Every ``mm init`` in a test reaches the offer, so a test clears the list
    before the run it is about.
    """
    from memtomem.cli import init_cmd

    calls: list[list[Path]] = []

    def _record(paths: list[Path], _state: dict) -> bool:
        calls.append(list(paths))
        return False

    monkeypatch.setattr(init_cmd, "_maybe_seed_initial_index", _record)
    return calls


class TestResetPending:
    """The reset did not run: the rows name it, then the index that follows it."""

    def test_non_interactive_rows_name_the_reset_then_the_forced_index(
        self, home: Path, onnx_extra: None, seed_calls: list[list[Path]]
    ) -> None:
        store = _minimal_store_with_notes(home)
        seed_calls.clear()

        result = store.init(*DENSE)

        assert result.exit_code == 0, result.output
        assert _next_step_rows(result.output) == [
            RESET_ROW,
            f"mm index --force {store.memory_dir}  ({REEMBEDS}; {OTHER_PATHS})",
            SEARCH_ROW,
            WEB_ROW,
        ]
        assert seed_calls == []

    def test_printed_rows_finish_the_switch_in_order(
        self, home: Path, onnx_extra: None, offline_embedder: None
    ) -> None:
        store = _minimal_store_with_notes(home)
        rows = _next_step_rows(store.init(*DENSE).output)
        reset_args, index_args = _command(rows[0]), _command(rows[1], store.memory_dir)

        # Before the reset, the row that follows it is refused, forced or not.
        assert _mm(*index_args).exit_code == 1
        assert _mm("index", str(store.memory_dir)).exit_code == 1

        assert _mm(*reset_args, "--yes").exit_code == 0
        indexed = _mm(*index_args)

        assert indexed.exit_code == 0, indexed.output
        mismatch, coverage = _store_state()
        assert mismatch is None, mismatch
        assert coverage == {"total": len(NOTES), "with_dense": len(NOTES)}

    def test_plain_index_after_the_reset_would_leave_the_chunks_without_vectors(
        self, home: Path, onnx_extra: None, offline_embedder: None
    ) -> None:
        """Why the row says ``--force``: the plain command succeeds and embeds nothing."""
        store = _minimal_store_with_notes(home)
        rows = _next_step_rows(store.init(*DENSE).output)
        assert _mm(*_command(rows[0]), "--yes").exit_code == 0

        plain = _mm("index", str(store.memory_dir))

        assert plain.exit_code == 0, plain.output
        assert _store_state()[1] == {"total": len(NOTES), "with_dense": 0}

    def test_forced_index_covers_one_directory_and_the_note_says_so(
        self, home: Path, onnx_extra: None, offline_embedder: None
    ) -> None:
        """Init re-run with another memory dir: the printed index names the new
        one, which holds none of the indexed files. The note sends the reader to
        the other paths, and the same command on the earlier one finishes it."""
        store = _minimal_store_with_notes(home)
        earlier = store.memory_dir
        store.memory_dir = home / "cwd" / "moved"
        store.memory_dir.mkdir()

        rows = _next_step_rows(store.init(*DENSE).output)

        assert rows[1] == f"mm index --force {store.memory_dir}  ({REEMBEDS}; {OTHER_PATHS})"
        assert _mm(*_command(rows[0]), "--yes").exit_code == 0
        assert _mm(*_command(rows[1], store.memory_dir)).exit_code == 0
        assert _store_state()[1] == {"total": len(NOTES), "with_dense": 0}

        assert _mm("index", "--force", str(earlier)).exit_code == 0
        assert _store_state()[1] == {"total": len(NOTES), "with_dense": len(NOTES)}

    def test_declined_reset_prints_the_same_rows_and_offers_no_seed(
        self,
        home: Path,
        onnx_extra: None,
        monkeypatch: pytest.MonkeyPatch,
        seed_calls: list[list[Path]],
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _minimal_store_with_notes(home)

        seed_calls.clear()

        # Wizard: memory dir, MCP "3" (skip), vector reset "n".
        result = store.init("--preset", "english", input=f"{store.memory_dir}\n3\nn\n")

        assert result.exit_code == 0, result.output
        assert "Skipped" in result.output
        assert _next_step_rows(result.output) == [
            RESET_ROW,
            f"mm index --force {store.memory_dir}  ({REEMBEDS}; {OTHER_PATHS})",
            SEARCH_ROW,
            WEB_ROW,
        ]
        assert seed_calls == []

    def test_switch_to_keyword_only_needs_the_reset_but_no_forced_index(
        self, home: Path, onnx_extra: None, offline_embedder: None
    ) -> None:
        """A ``none`` target holds no vectors: nothing to re-embed after the reset."""
        store = Store(home)
        assert store.init(*DENSE).exit_code == 0
        _seed_notes()
        assert _store_state()[1] == {"total": len(NOTES), "with_dense": len(NOTES)}

        result = store.init("--preset", "minimal")

        assert result.exit_code == 0, result.output
        rows = _next_step_rows(result.output)
        assert rows == [RESET_ROW, f"mm index {store.memory_dir}", SEARCH_ROW, WEB_ROW]
        index_args = _command(rows[1], store.memory_dir)
        assert _mm(*index_args).exit_code == 1
        assert _mm(*_command(rows[0]), "--yes").exit_code == 0
        indexed = _mm(*index_args)
        assert indexed.exit_code == 0, indexed.output
        assert _store_state()[0] is None

    def test_keyword_index_recovery_list_is_pointed_at_not_numbered_twice(
        self, home: Path, onnx_extra: None
    ) -> None:
        """Minimal -> Korean also changes the tokenizer, and init already prints
        "Run in order: 1. embedding-reset ... 2. config set search.tokenizer ...".
        The rows point at that list, so the reset is numbered once and the
        tokenizer rebuild is not dropped from the sequence."""
        store = _minimal_store_with_notes(home)

        result = store.init("--preset", "korean")

        assert result.exit_code == 0, result.output
        plain = click.unstyle(result.output)
        assert "Run in order:" in plain
        assert _next_step_rows(result.output) == [
            POINTER_ROW,
            f"mm index --force {store.memory_dir}  ({REEMBEDS}; {OTHER_PATHS})",
            SEARCH_ROW,
            WEB_ROW,
        ]
        numbered = [line.strip() for line in plain.splitlines() if re.match(r"\s+\d+\. ", line)]
        assert [line for line in numbered if "embedding-reset" in line] == [
            "1. mm embedding-reset --mode apply-current"
        ]
        assert [line for line in numbered if "search.tokenizer" in line] == [
            "2. mm config set search.tokenizer kiwipiepy"
        ]


class TestResetAccepted:
    """The wizard reset the vector index: what is left depends on what survived."""

    def test_surviving_chunks_get_the_forced_index_and_no_seed_offer(
        self,
        home: Path,
        onnx_extra: None,
        monkeypatch: pytest.MonkeyPatch,
        seed_calls: list[list[Path]],
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = _minimal_store_with_notes(home)
        seed_calls.clear()

        result = store.init("--preset", "english", input=f"{store.memory_dir}\n3\ny\n")

        assert result.exit_code == 0, result.output
        assert "Vector index reset" in result.output
        assert _next_step_rows(result.output) == [
            f"mm index --force {store.memory_dir}  "
            f"({REEMBEDS}; {PLAIN_WRITES_NOTHING}; {OTHER_PATHS})",
            SEARCH_ROW,
            WEB_ROW,
        ]
        assert seed_calls == []

    def test_store_without_chunks_keeps_the_ordinary_rows_and_the_seed_offer(
        self,
        home: Path,
        onnx_extra: None,
        monkeypatch: pytest.MonkeyPatch,
        seed_calls: list[list[Path]],
    ) -> None:
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        store = Store(home)
        assert store.init("--preset", "minimal").exit_code == 0
        # Creates the database without a chunk in it.
        assert _mm("index", str(store.memory_dir)).exit_code == 0
        assert store.db.exists()
        seed_calls.clear()

        result = store.init("--preset", "english", input=f"{store.memory_dir}\n3\ny\n")

        assert result.exit_code == 0, result.output
        assert "Vector index reset" in result.output
        assert _next_step_rows(result.output) == [
            f"mm index {store.memory_dir}",
            SEARCH_ROW,
            WEB_ROW,
        ]
        assert seed_calls == [[store.memory_dir]]

    def test_reset_to_keyword_only_keeps_the_ordinary_rows(
        self,
        home: Path,
        onnx_extra: None,
        offline_embedder: None,
        monkeypatch: pytest.MonkeyPatch,
        seed_calls: list[list[Path]],
    ) -> None:
        store = Store(home)
        assert store.init(*DENSE).exit_code == 0
        _seed_notes()
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        seed_calls.clear()

        result = store.init("--preset", "minimal", input=f"{store.memory_dir}\n3\ny\n")

        assert result.exit_code == 0, result.output
        assert "Vector index reset" in result.output
        assert _next_step_rows(result.output) == [
            f"mm index {store.memory_dir}",
            SEARCH_ROW,
            WEB_ROW,
        ]
        assert seed_calls == [[store.memory_dir]]


def test_a_check_that_fails_after_recording_the_switch_leaves_no_switch_behind(
    home: Path, onnx_extra: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch is recorded before the store is closed. If closing fails, the
    run could not finish with that store, so the summary must not go on to
    print commands for it: the state says unverified and holds no switch."""
    from memtomem.cli import init_cmd
    from memtomem.storage.sqlite_backend import SqliteBackend

    store = _minimal_store_with_notes(home)
    real_close = SqliteBackend.close
    seen: list[object] = []

    async def _close_then_fail(self) -> None:
        await real_close(self)
        raise OSError("close failed")

    # Called by the summary after the check, with the wizard's state.
    real_banner = init_cmd._emit_cwd_runtime_mismatch_banner

    def _record(state: dict) -> None:
        seen.append((state.get("_embedding_switch"), state["_active_db_status"].status))
        real_banner(state)

    monkeypatch.setattr(init_cmd, "_emit_cwd_runtime_mismatch_banner", _record)
    monkeypatch.setattr(SqliteBackend, "close", _close_then_fail)

    result = store.init(*DENSE)

    assert result.exit_code == 0, result.output
    assert "could not check DB embedding state" in result.output
    assert seen == [(None, "unverified")]


def test_config_show_lists_every_memory_dir_the_index_row_refers_to(home: Path) -> None:
    """The several-directories note sends the reader to ``mm config show``."""
    import json

    store = Store(home)
    assert store.init("--preset", "minimal").exit_code == 0
    config_file = home / ".memtomem" / "config.json"
    data = json.loads(config_file.read_text(encoding="utf-8"))
    dirs = [str(store.memory_dir), str(home / "cwd" / "team-notes"), str(home / "cwd" / "plans")]
    data["indexing"]["memory_dirs"] = dirs
    config_file.write_text(json.dumps(data), encoding="utf-8")

    shown = _mm("config", "show")

    assert shown.exit_code == 0, shown.output
    listed = next(line for line in shown.output.splitlines() if " memory_dirs = " in line)
    for directory in dirs:
        assert repr(Path(directory)) in listed


class TestSummaryRows:
    """The summary block alone, for the shapes a temp HOME run does not reach."""

    @staticmethod
    def _summary(
        state: dict,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> tuple[str, list[list[Path]]]:
        from memtomem.cli import init_cmd

        from .helpers import set_home

        set_home(monkeypatch, tmp_path)
        calls: list[list[Path]] = []
        monkeypatch.setattr(
            init_cmd, "_maybe_seed_initial_index", lambda paths, _s: bool(calls.append(paths))
        )
        init_cmd._write_config_and_summary(state, tmp_path)
        return click.unstyle(capsys.readouterr().out), calls

    @pytest.mark.parametrize(
        ("reset_done", "reembed", "note"),
        [
            (
                False,
                True,
                f"{REEMBEDS}; {REPEAT}; {OTHER_PATHS}",
            ),
            (False, False, REPEAT),
            (
                True,
                True,
                f"{REEMBEDS}; {PLAIN_WRITES_NOTHING}; {REPEAT}; {OTHER_PATHS}",
            ),
        ],
    )
    def test_several_memory_dirs_repeat_the_index_row_instead_of_reindex_all(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        reset_done: bool,
        reembed: bool,
        note: str,
    ) -> None:
        from memtomem.cli.init_cmd import _EmbeddingSwitch

        state = _make_init_state(tmp_path)
        state["provider_dirs"] = [str(tmp_path / "claude-memory"), str(tmp_path / "claude-plans")]
        state["_embedding_switch"] = _EmbeddingSwitch(reset_done=reset_done, reembed=reembed)

        out, calls = self._summary(state, tmp_path, monkeypatch, capsys)

        force = "--force " if reembed else ""
        index_row = f"mm index {force}{state['memory_dir']}  ({note})"
        expected = [index_row, SEARCH_ROW, WEB_ROW]
        if not reset_done:
            expected.insert(0, RESET_ROW)
        assert _next_step_rows(out) == expected
        assert "Reindex All" not in out
        assert calls == []

    def test_uvx_run_prints_both_recovery_rows_as_uvx_commands(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A bare ``mm`` does not exist after a ``uvx`` run, so neither the reset
        nor the index that follows it may be printed as one."""
        from memtomem.cli.init_cmd import _EmbeddingSwitch

        state = _make_init_state(tmp_path)
        state["_profile"] = _make_test_profile(mm_binary_origin="uvx")
        state["_embedding_switch"] = _EmbeddingSwitch(reset_done=False, reembed=False)

        out, _calls = self._summary(state, tmp_path, monkeypatch, capsys)

        uvx = 'uvx --python 3.12 --from "memtomem[all]" memtomem'
        assert _next_step_rows(out)[:2] == [
            f"{uvx} embedding-reset --mode apply-current  "
            f"(finishes the embedding switch; {STOP_FIRST})",
            f"{uvx} index {state['memory_dir']}",
        ]

    @pytest.mark.parametrize("status", ["changed", "unverified"])
    def test_an_unchecked_active_database_keeps_its_own_rows(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        status: str,
    ) -> None:
        """The switch was diagnosed on a store that is no longer the active one,
        so its commands would act on another database."""
        from memtomem.cli.init_cmd import _ActiveDbStatus, _EmbeddingSwitch

        state = _make_init_state(tmp_path)
        checked = Path(state["db_path"])
        active = tmp_path / "other.db" if status == "changed" else None
        state["_active_db_status"] = _ActiveDbStatus(
            status,  # type: ignore[arg-type]
            checked,
            active,
        )
        state["_embedding_switch"] = _EmbeddingSwitch(reset_done=False, reembed=True)

        out, calls = self._summary(state, tmp_path, monkeypatch, capsys)

        rows = _next_step_rows(out)
        assert rows[0].startswith("mm config show  (active database")
        assert rows[1:] == [SEARCH_ROW, WEB_ROW]
        assert "apply-current" not in out
        assert "index --force" not in out
        assert calls == []

    def test_no_switch_keeps_the_ordinary_rows(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        state = _make_init_state(tmp_path)

        out, calls = self._summary(state, tmp_path, monkeypatch, capsys)

        assert _next_step_rows(out) == [f"mm index {state['memory_dir']}", SEARCH_ROW, WEB_ROW]
        assert len(calls) == 1
