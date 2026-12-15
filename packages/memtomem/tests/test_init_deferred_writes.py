"""`mm init` writes nothing a wizard step confirmed until the config is saved (#4023).

The memory-directory step used to create the directory on the user's ``y``, and the hooks
step used to write ``.memtomem/settings.json`` and merge into ``~/.claude/settings.json`` on
the user's ``y``. Quitting at a later step, or going back and choosing differently, left those
writes behind with no config saved. Both writes now happen right after ``config.json`` is
written.

HOME is the working directory here, so the hooks fan-out runs for real (a project directory
other than HOME would meet the host-write guard instead).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem._runtime_paths import _hint_quote

from .helpers import set_home

# Advanced answers after the memory directory and its "Create it?" answer: storage default,
# no auto-ns + default namespace, top_k default + no decay, english.
_MIDDLE = ["", "n", "", "", "n", "1"]


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    set_home(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".claude").mkdir()
    monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path / ".kimi-code"))
    monkeypatch.setattr("memtomem.cli.init_cmd._isatty", lambda: True)
    monkeypatch.setattr("memtomem.cli.init_cmd._claude_cli_found", lambda: False)
    monkeypatch.setattr(
        "memtomem.config._detect_provider_dirs",
        lambda: {"claude-memory": [], "claude-plans": [], "codex": []},
    )


def _invoke(args: list[str], answers: list[str]):  # type: ignore[no-untyped-def]
    from memtomem.cli.init_cmd import init

    return CliRunner().invoke(init, args, input="\n".join([*answers, ""]))


def _config(tmp_path: Path) -> Path:
    return tmp_path / ".memtomem" / "config.json"


def _canonical(tmp_path: Path) -> Path:
    return tmp_path / ".memtomem" / "settings.json"


def _claude_settings(tmp_path: Path) -> Path:
    return tmp_path / ".claude" / "settings.json"


def _primary_memory_dir(tmp_path: Path) -> Path:
    data = json.loads(_config(tmp_path).read_text(encoding="utf-8"))
    first = data["indexing"]["memory_dirs"][0]
    return (tmp_path / Path(first).expanduser()).resolve()


class TestQuitLeavesNothing:
    def test_quit_at_storage_after_confirming_the_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The issue's measurement: create ``y``, then ``q`` at the storage prompt."""
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "memories"
        result = _invoke(["--advanced", "--mcp", "skip"], ["1", "n", str(memory_dir), "y", "q"])

        assert result.exit_code == 0, result.output
        assert "5. Storage" in result.output
        assert "Wizard cancelled" in result.output
        assert not memory_dir.exists()
        assert not _config(tmp_path).exists()

    def test_quit_at_connect_after_confirming_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "q"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert "10. Connect to AI Editor" in result.output
        assert "Wizard cancelled" in result.output
        assert not memory_dir.exists()
        assert not _canonical(tmp_path).exists()
        assert not _claude_settings(tmp_path).exists()
        assert not _config(tmp_path).exists()

    def test_back_from_connect_then_quit_at_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The issue's unmeasured case: hooks ``y``, ``b`` at connect, ``q`` at hooks."""
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "b", "q"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert result.output.count("9. Claude Code Hooks") == 2, result.output
        assert "Wizard cancelled" in result.output
        assert not memory_dir.exists()
        assert not _canonical(tmp_path).exists()
        assert not _claude_settings(tmp_path).exists()
        assert not _config(tmp_path).exists()

    def test_failed_config_save_applies_no_confirmed_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)

        def refuse(*_a: object, **_k: object) -> None:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("memtomem.config._atomic_write_json", refuse)
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code != 0
        assert "Writing configuration" in result.output
        assert not memory_dir.exists()
        assert not _canonical(tmp_path).exists()
        assert not _claude_settings(tmp_path).exists()
        assert not _config(tmp_path).exists()


class TestBackNavigation:
    def test_another_directory_after_going_back_drops_the_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        first = tmp_path / "first"
        second = tmp_path / "second"
        second.mkdir()
        # picker: preset 1; dir A + create; "b" at connect; existing dir B; skip.
        result = _invoke([], ["1", str(first), "y", "b", str(second), "3"])

        assert result.exit_code == 0, result.output
        assert "Setup complete" in result.output
        assert not first.exists()
        assert _primary_memory_dir(tmp_path) == second.resolve()

    def test_same_directory_after_going_back_is_asked_again_and_created(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "memories"
        result = _invoke([], ["1", str(memory_dir), "y", "b", str(memory_dir), "y", "3"])

        assert result.exit_code == 0, result.output
        assert result.output.count("doesn't exist. Create it?") == 2, result.output
        assert memory_dir.is_dir()
        assert _primary_memory_dir(tmp_path) == memory_dir.resolve()


class TestAppliedAfterTheConfig:
    def test_completed_run_creates_the_directory_and_the_hooks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        calls: list[Path] = []
        from memtomem.context import settings as settings_mod

        real = settings_mod.generate_all_settings

        def recording(project_root: Path, **kwargs: object):  # type: ignore[no-untyped-def]
            calls.append(project_root)
            return real(project_root, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("memtomem.context.settings.generate_all_settings", recording)
        memory_dir = tmp_path / "memories"
        # What exists when the report after the config write runs: the writes come
        # before it, so a report that raises cannot skip them.
        seen_at_report: list[tuple[bool, bool, bool, bool]] = []
        from memtomem.cli import init_cmd

        real_report = init_cmd._emit_preserved_block

        def report(*a: object, **k: object) -> None:
            seen_at_report.append(
                (
                    _config(tmp_path).is_file(),
                    memory_dir.is_dir(),
                    _canonical(tmp_path).is_file(),
                    _claude_settings(tmp_path).is_file(),
                )
            )
            real_report(*a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(init_cmd, "_emit_preserved_block", report)
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        out = result.output
        assert f"Will create {memory_dir} when setup finishes." in out
        assert memory_dir.is_dir()
        assert _canonical(tmp_path).is_file()
        assert len(calls) == 1
        assert seen_at_report == [(True, True, True, True)]
        assert out.index("  Config: ") < out.index(f"  Created {memory_dir}")
        assert out.index("  Config: ") < out.index("Created .memtomem/settings.json")

    def test_directory_create_failure_is_reported_and_the_config_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "my memories"
        real_mkdir = Path.mkdir

        def mkdir(self: Path, *a: object, **k: object) -> None:
            if self == memory_dir:
                raise PermissionError(13, "Permission denied", str(self))
            real_mkdir(self, *a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "mkdir", mkdir)
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "n", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert f"Could not create '{memory_dir}'" in result.output
        assert "Permission denied" in result.output
        # The suggested command names the path as one argument, after `--`.
        hint = f"    mm index -- {_hint_quote(memory_dir)}"
        assert hint in result.output.splitlines()
        assert "Setup complete" in result.output
        assert not memory_dir.exists()
        assert _config(tmp_path).is_file()

    def test_a_path_with_a_nul_is_asked_again_before_anything_is_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", f"{tmp_path}/bad\x00dir", str(memory_dir), "y", *_MIDDLE, "n", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert "A directory path cannot contain a NUL character." in result.output
        assert "Setup complete" in result.output
        assert memory_dir.is_dir()
        assert _primary_memory_dir(tmp_path) == memory_dir.resolve()

    def test_a_path_under_a_file_is_asked_again_before_anything_is_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        blocker = tmp_path / "notes.md"
        blocker.write_text("not a directory\n", encoding="utf-8")
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(blocker / "child"), str(memory_dir), "y", *_MIDDLE, "n", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert f"'{blocker}' is not a directory" in result.output
        assert result.output.count("doesn't exist. Create it?") == 1, result.output
        assert "Setup complete" in result.output
        assert memory_dir.is_dir()
        assert _primary_memory_dir(tmp_path) == memory_dir.resolve()

    def test_hooks_file_write_failure_skips_the_fan_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)
        canonical = _canonical(tmp_path)
        real_write = Path.write_text

        def write_text(self: Path, *a: object, **k: object) -> int:
            if self == canonical:
                raise OSError(28, "No space left on device", str(self))
            return real_write(self, *a, **k)  # type: ignore[arg-type]

        monkeypatch.setattr(Path, "write_text", write_text)
        fanned: list[Path] = []
        monkeypatch.setattr(
            "memtomem.context.settings.generate_all_settings",
            lambda project_root, **_: fanned.append(project_root) or {},
        )
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert "Could not write '.memtomem/settings.json'" in result.output
        assert "No space left on device" in result.output
        assert fanned == []
        assert "Setup complete" in result.output
        assert _config(tmp_path).is_file()

    def test_hooks_fan_out_os_error_is_reported_and_the_run_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _setup(tmp_path, monkeypatch)

        def refuse(project_root: Path, **_: object) -> dict:
            raise PermissionError(13, "Permission denied", str(project_root))

        monkeypatch.setattr("memtomem.context.settings.generate_all_settings", refuse)
        memory_dir = tmp_path / "memories"
        answers = ["1", "n", str(memory_dir), "y", *_MIDDLE, "y", "3"]
        result = _invoke(["--advanced"], answers)

        assert result.exit_code == 0, result.output
        assert "Setting up the Claude Code hooks stopped" in result.output
        assert "Some settings files may already have been updated" in result.output
        assert "Permission denied" in result.output
        assert "mm context sync --include=settings" in result.output
        assert "Setup complete" in result.output
        assert memory_dir.is_dir()
        assert _config(tmp_path).is_file()
