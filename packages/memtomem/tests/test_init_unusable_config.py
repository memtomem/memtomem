"""``mm init`` over a ``config.json`` it cannot merge into (#4364)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from .helpers import set_home
from .test_init_cmd import _make_init_state

posix_not_root = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permission bits that the current user is bound by",
)

_UNUSABLE_CONFIGS = {
    "invalid-json": b'{"embedding": ',
    "not-utf8": b'{"embedding": {"model": "caf\xe9"}}',
    "list": b"[1, 2]",
    "number": b"5",
    "string": b'"text"',
    "null": b"null",
}


class TestUnusableConfig:
    """What init cannot merge into is backed up, then starts over from empty (#4364)."""

    @staticmethod
    def _config(home: Path, monkeypatch: pytest.MonkeyPatch, content: bytes) -> Path:
        set_home(monkeypatch, home)
        config_path = home / ".memtomem" / "config.json"
        config_path.parent.mkdir()
        config_path.write_bytes(content)
        return config_path

    @staticmethod
    def _backups(config_path: Path) -> list[Path]:
        return sorted(config_path.parent.glob("config.json.bak-*"))

    @pytest.mark.parametrize("fresh", [False, True])
    @pytest.mark.parametrize("shape", list(_UNUSABLE_CONFIGS))
    def test_the_command_recovers_from_an_unusable_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, fresh: bool
    ) -> None:
        """Through the command, so every step that reads the file before the save counts."""
        from click.testing import CliRunner

        from memtomem.cli import cli

        content = _UNUSABLE_CONFIGS[shape]
        config_path = self._config(tmp_path, monkeypatch, content)
        argv = ["init", "--non-interactive", "--provider", "none", "--mcp", "skip"]
        argv += ["--memory-dir", str(tmp_path / "notes"), *(["--fresh"] if fresh else [])]
        result = CliRunner().invoke(cli, argv)

        assert result.exit_code == 0, result.output
        assert [b.read_bytes() for b in self._backups(config_path)] == [content]
        assert result.output.count("config.json was unreadable (") == 1
        assert self._backups(config_path)[0].name in result.output
        assert (
            json.loads(config_path.read_text(encoding="utf-8"))["embedding"]["provider"] == "none"
        )

    @pytest.mark.parametrize("fresh", [False, True])
    def test_a_section_init_writes_starts_over(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        fresh: bool,
    ) -> None:
        from memtomem.cli.init_cmd import _write_config_and_summary

        content = b'{"embedding": 5, "namespace": [], "webhook": {"url": "https://h.example/x"}}'
        config_path = self._config(tmp_path, monkeypatch, content)
        state = _make_init_state(tmp_path)
        state["provider_rules"] = [("codex", {"path_glob": "~/.codex/**", "namespace": "codex"})]
        _write_config_and_summary(state, tmp_path, fresh=fresh)

        assert [b.read_bytes() for b in self._backups(config_path)] == [content]
        assert "[embedding], [namespace] in config.json was not usable" in (capsys.readouterr().out)
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["embedding"]["provider"] == "none"
        assert saved["namespace"]["rules"] == [state["provider_rules"][0][1]]
        assert saved["webhook"] == {"url": "https://h.example/x"}

    @pytest.mark.parametrize("fresh", [False, True])
    @pytest.mark.parametrize("rules", [5, [5, {"path_glob": "a/**", "namespace": "mine"}]])
    def test_rules_that_cannot_be_added_to(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rules: object, fresh: bool
    ) -> None:
        from memtomem.cli.init_cmd import _write_config_and_summary

        content = json.dumps({"namespace": {"rules": rules}}).encode()
        config_path = self._config(tmp_path, monkeypatch, content)
        state = _make_init_state(tmp_path)
        added = {"path_glob": "~/.codex/**", "namespace": "codex"}
        state["provider_rules"] = [("codex", added)]
        _write_config_and_summary(state, tmp_path, fresh=fresh)

        assert [b.read_bytes() for b in self._backups(config_path)] == [content]
        saved = json.loads(config_path.read_text(encoding="utf-8"))["namespace"]["rules"]
        assert saved == ([rules[1], added] if isinstance(rules, list) else [added])

    def test_rules_are_left_alone_when_none_are_added(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.cli.init_cmd import _write_config_and_summary

        content = b'{"namespace": {"rules": [5]}}'
        config_path = self._config(tmp_path, monkeypatch, content)
        _write_config_and_summary(_make_init_state(tmp_path), tmp_path)

        assert self._backups(config_path) == []
        assert json.loads(config_path.read_text(encoding="utf-8"))["namespace"]["rules"] == [5]

    @posix_not_root
    @pytest.mark.requires_symlinks
    @pytest.mark.parametrize("fresh", [False, True])
    def test_a_file_that_may_not_be_read_is_not_a_missing_one(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        fresh: bool,
    ) -> None:
        """A link into a closed directory: Python 3.14's ``Path.exists()`` says ``False``."""
        from memtomem.cli.init_cmd import _write_config_and_summary

        set_home(monkeypatch, tmp_path)
        closed = tmp_path / "closed"
        closed.mkdir()
        (closed / "real.json").write_text('{"mmr": {"enabled": true}}', encoding="utf-8")
        config_path = tmp_path / ".memtomem" / "config.json"
        config_path.parent.mkdir()
        config_path.symlink_to(closed / "real.json")
        state = _make_init_state(tmp_path)
        state["_scripted_memory_dir"] = str(tmp_path / "notes")
        # The 3.14 answer on every version, so the test does not depend on it.
        monkeypatch.setattr(Path, "exists", lambda self, **_: os.path.exists(self))
        closed.chmod(0)
        try:
            with pytest.raises(SystemExit) as stopped:
                _write_config_and_summary(state, tmp_path, fresh=fresh)
        finally:
            closed.chmod(0o700)

        assert stopped.value.code == 1
        assert "Aborting to avoid data loss" in capsys.readouterr().out
        assert config_path.is_symlink()
        assert self._backups(config_path) == []
        assert not (tmp_path / "notes").exists()

    def test_a_section_init_does_not_write_is_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.cli.init_cmd import _write_config_and_summary

        config_path = self._config(tmp_path, monkeypatch, b'{"webhook": 5}')
        _write_config_and_summary(_make_init_state(tmp_path), tmp_path)

        assert self._backups(config_path) == []
        assert json.loads(config_path.read_text(encoding="utf-8"))["webhook"] == 5

    @pytest.mark.parametrize(
        ("content", "fresh"),
        [
            *((content, False) for content in _UNUSABLE_CONFIGS.values()),
            (b'{"embedding": 5}', False),
            (b'{"mmr": {"enabled": true}}', True),
        ],
        ids=[*_UNUSABLE_CONFIGS, "section", "fresh"],
    )
    def test_nothing_is_replaced_or_created_without_a_backup(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        content: bytes,
        fresh: bool,
    ) -> None:
        from memtomem.cli import init_cmd

        config_path = self._config(tmp_path, monkeypatch, content)
        state = _make_init_state(tmp_path)
        state["_scripted_memory_dir"] = str(tmp_path / "notes")
        saved: list[str] = []

        def no_space(source: object, target: object) -> None:
            Path(str(target)).write_bytes(b"part of it")
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(init_cmd.shutil, "copy2", no_space)
        with pytest.raises(SystemExit) as stopped:
            init_cmd._write_config_and_summary(
                state, tmp_path, fresh=fresh, after_config_save=lambda: saved.append("saved")
            )

        assert stopped.value.code == 1
        assert "Aborting to avoid data loss" in capsys.readouterr().out
        assert config_path.read_bytes() == content
        assert self._backups(config_path) == []
        assert not (tmp_path / "notes").exists()
        assert saved == []

    def test_one_backup_serves_both_reasons_and_replaces_no_earlier_one(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A second run in the same second, and a run with two reasons to back up."""
        from memtomem.cli import init_cmd

        content = b'{"embedding": 5, "mmr": {"enabled": true}}'
        config_path = self._config(tmp_path, monkeypatch, content)
        monkeypatch.setattr(init_cmd.time, "time", lambda: 1_700_000_000.5)
        earlier = config_path.with_name("config.json.bak-1700000000")
        earlier.write_bytes(b"an earlier backup")
        init_cmd._write_config_and_summary(_make_init_state(tmp_path), tmp_path, fresh=True)

        assert {b.name: b.read_bytes() for b in self._backups(config_path)} == {
            earlier.name: b"an earlier backup",
            f"{earlier.name}-1": content,
        }
        assert "mmr" not in json.loads(config_path.read_text(encoding="utf-8"))
