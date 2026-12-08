"""``mm init`` refuses a ``file:`` SQLite DB path before saving it (#4012).

Storage refuses a ``file:`` ``storage.sqlite_path`` (#3977), so a value init saved would
make the first command that opens storage fail after a setup that reported success.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.storage.sqlite_backend import FILE_URI_STORE_REFUSAL

from .helpers import set_home


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIMI_CODE_HOME", str(home / ".kimi-code"))
    monkeypatch.setattr(
        "memtomem.config._detect_provider_dirs",
        lambda: {"claude-memory": [], "claude-plans": [], "codex": []},
    )
    return home


def _saved_sqlite_path(home: Path) -> str:
    data = json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))
    return data["storage"]["sqlite_path"]


def _refusal_count(output: str) -> int:
    # Click may wrap a long BadParameter message; compare with whitespace collapsed.
    return " ".join(output.split()).count(FILE_URI_STORE_REFUSAL)


class TestDbPathFlag:
    @pytest.mark.parametrize("value", ["file:literal.db", "./file:x.db", "file:///tmp/x.db"])
    def test_non_interactive_refuses_before_anything_is_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        home = _isolate(tmp_path, monkeypatch)
        mem_dir = tmp_path / "mem"
        result = CliRunner().invoke(
            cli,
            [
                "init",
                "--non-interactive",
                "--provider",
                "none",
                "--memory-dir",
                str(mem_dir),
                "--db-path",
                value,
                "--mcp",
                "skip",
            ],
        )
        assert result.exit_code == 2, result.output
        assert "--db-path" in result.output
        assert _refusal_count(result.output) == 1, result.output
        assert not (home / ".memtomem" / "config.json").exists()
        assert not mem_dir.exists()

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["--preset", "minimal"], id="preset"),
            pytest.param([], id="picker"),
        ],
    )
    def test_interactive_branches_refuse_before_any_prompt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
    ) -> None:
        home = _isolate(tmp_path, monkeypatch)
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        # No stdin: a prompt that was read would end as "Wizard cancelled", exit 0.
        result = CliRunner().invoke(
            cli, ["init", *args, "--db-path", "file:x.db", "--mcp", "skip"], input=""
        )
        assert result.exit_code == 2, result.output
        assert _refusal_count(result.output) == 1, result.output
        assert "Wizard cancelled" not in result.output
        assert not (home / ".memtomem" / "config.json").exists()

    def test_absolute_path_is_still_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home = _isolate(tmp_path, monkeypatch)
        db = tmp_path / "db" / "memtomem.db"
        result = CliRunner().invoke(
            cli,
            [
                "init",
                "--non-interactive",
                "--provider",
                "none",
                "--memory-dir",
                str(tmp_path / "mem"),
                "--db-path",
                str(db),
                "--mcp",
                "skip",
            ],
        )
        assert result.exit_code == 0, result.output
        assert Path(_saved_sqlite_path(home)).expanduser() == db


class TestStoragePrompt:
    def test_asks_again_for_a_file_uri(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from memtomem.cli import init_cmd

        # The step expands `~` for its default; keep that off the real home.
        set_home(monkeypatch, tmp_path)
        answers = iter(["file:a.db", "./file:b.db", "/abs/x.db"])
        monkeypatch.setattr(init_cmd, "nav_prompt", lambda *_a, **_k: next(answers))
        monkeypatch.setattr(init_cmd, "step_header", lambda *_a, **_k: None)
        state: dict = {}

        init_cmd._step_storage(state)

        assert state["db_path"] == "/abs/x.db"
        assert next(answers, None) is None
        assert _refusal_count(capsys.readouterr().out) == 2

    @pytest.mark.parametrize(
        ("args", "picker"),
        [
            pytest.param(["--advanced"], [], id="advanced-flag"),
            # The picker's last entry is Advanced: three presets, then [4].
            pytest.param([], ["4"], id="picker-advanced"),
        ],
    )
    def test_advanced_back_navigation_refuses_and_saves_the_replacement(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        args: list[str],
        picker: list[str],
    ) -> None:
        home = _isolate(tmp_path, monkeypatch)
        monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
        memory_dir = tmp_path / "memories"
        first = tmp_path / "first.db"
        replacement = tmp_path / "replacement.db"
        # Embedding 1, no reranker, memory dir + create; storage: a valid path, then
        # back from Namespace, a `file:` answer and its replacement; no auto-ns +
        # default namespace, top_k default + no decay, english, no hooks.
        answers = [
            "1",
            "n",
            str(memory_dir),
            "y",
            str(first),
            "b",
            "file:bad.db",
            str(replacement),
            "n",
            "",
            "",
            "n",
            "1",
            "n",
            "",
        ]
        result = CliRunner().invoke(
            cli, ["init", *args, "--mcp", "skip"], input="\n".join(picker + answers)
        )
        assert result.exit_code == 0, result.output
        assert "Setup complete" in result.output
        assert _refusal_count(result.output) == 1, result.output
        assert Path(_saved_sqlite_path(home)).expanduser() == replacement
