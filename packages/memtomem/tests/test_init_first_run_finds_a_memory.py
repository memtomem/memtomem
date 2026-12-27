"""Pressing Enter through ``mm init`` leaves something to find.

The seed prompt defaulted to No and a machine without notes got no prompt at
all, so the accepted defaults ended in an empty store.
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from memtomem.cli import _first_note, init_cmd

from .test_init_fts_tokenizer_rebuild import _mm, home as home

#: Preset, memory directory, create it, connect an editor (skipped by --mcp).
MINIMAL_THEN_DEFAULTS = "1\n" + "\n" * 8


@pytest.fixture(autouse=True)
def terminal(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CliRunner's stdin is not a terminal; the wizard and the seed ask for one."""
    monkeypatch.setattr(init_cmd, "_isatty", lambda: True)
    real = init_cmd._maybe_seed_initial_index

    def on_a_terminal(paths, state):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("sys.stdin.isatty", lambda: True)
            return real(paths, state)

    monkeypatch.setattr(init_cmd, "_maybe_seed_initial_index", on_a_terminal)


def test_defaults_on_an_empty_machine_write_and_find_a_first_note(home: Path) -> None:
    result = _mm("init", "--mcp", "skip", input=MINIMAL_THEN_DEFAULTS)

    assert result.exit_code == 0, result.output
    note = home / "memories" / _first_note.FIRST_NOTE_NAME
    assert "was installed on this computer on" in note.read_text(encoding="utf-8")
    found = _mm("search", "memtomem installed")
    assert found.exit_code == 0, found.output
    assert _first_note.FIRST_NOTE_NAME in found.output


def test_defaults_index_the_notes_that_are_there(home: Path) -> None:
    memories = home / "memories"
    memories.mkdir()
    (memories / "a.md").write_text("# a\n\npurple walrus\n", encoding="utf-8")

    result = _mm("init", "--mcp", "skip", input=MINIMAL_THEN_DEFAULTS)

    assert result.exit_code == 0, result.output
    assert "purple walrus" in _mm("search", "walrus").output
    assert not (memories / _first_note.FIRST_NOTE_NAME).exists()


@pytest.mark.parametrize("text", ["", "\n\n"])
def test_defaults_with_only_an_empty_note_find_a_first_note(home: Path, text: str) -> None:
    memories = home / "memories"
    memories.mkdir()
    (memories / "a.md").write_text(text, encoding="utf-8")

    result = _mm("init", "--mcp", "skip", input=MINIMAL_THEN_DEFAULTS + "\n")

    assert result.exit_code == 0, result.output
    assert "holds text to search" in result.output
    assert _first_note.FIRST_NOTE_NAME in _mm("search", "memtomem installed").output


def _seeded(home: Path, name: str, text: str) -> str:
    memories = home / "memories"
    memories.mkdir()
    (memories / name).write_text(text, encoding="utf-8")
    result = _mm("init", "--mcp", "skip", input=MINIMAL_THEN_DEFAULTS + "\n")
    assert result.exit_code == 0, result.output
    return result.output


def test_defaults_with_only_a_secret_find_a_first_note(home: Path) -> None:
    output = _seeded(home, "a.md", "api_key = " + "sk-" + "a1B2" * 12 + "\n")

    assert "blocked" in output
    assert _first_note.FIRST_NOTE_NAME in _mm("search", "memtomem installed").output


def _refuse_reads(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    from memtomem.indexing import engine

    real = engine._read_source_bytes

    def refuse(path: Path, *args: object, **kwargs: object):
        if Path(path).name in names:
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(engine, "_read_source_bytes", refuse)


def test_defaults_with_only_an_unreadable_note_find_a_first_note(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_reads(monkeypatch, "a.md")

    output = _seeded(home, "a.md", "purple walrus\n")

    assert "a.md: cannot be read" in output
    assert _first_note.FIRST_NOTE_NAME in _mm("search", "memtomem installed").output


def test_a_first_note_that_cannot_be_indexed_is_not_a_finished_setup(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse_reads(monkeypatch, _first_note.FIRST_NOTE_NAME)

    result = _mm("init", "--mcp", "skip", input=MINIMAL_THEN_DEFAULTS)

    assert result.exit_code == 1
    assert "Setup is not complete" in result.output


def test_an_empty_file_with_the_notes_name_is_not_a_first_note(home: Path) -> None:
    _seeded(home, _first_note.FIRST_NOTE_NAME, "")

    assert "was installed on this computer" in _mm("search", "memtomem installed").output


def test_a_folder_of_json_is_offered_as_what_it_is(home: Path) -> None:
    output = _seeded(home, "a.json", '{"walrus": "purple"}')

    assert "nothing to search yet" not in output
    assert "purple" in _mm("search", "walrus").output
    assert not (home / "memories" / _first_note.FIRST_NOTE_NAME).exists()


def test_the_first_note_is_the_only_file_it_indexes(home: Path) -> None:
    output = _seeded(home, "a.jsonl", '{"walrus": "purple"}\n')

    assert "1 file(s)" in output
    assert "purple" not in _mm("search", "walrus").output


def test_declining_writes_no_note(home: Path) -> None:
    result = _mm("init", "--mcp", "skip", input="1\n\n\nn\n")

    assert result.exit_code == 0, result.output
    assert list((home / "memories").iterdir()) == []


def test_an_existing_note_is_not_rewritten(tmp_path: Path) -> None:
    note = tmp_path / _first_note.FIRST_NOTE_NAME
    note.write_text("mine\n", encoding="utf-8")

    written = _first_note.write_first_note(tmp_path)

    assert written is not None and written != note
    assert note.read_text(encoding="utf-8") == "mine\n"
    # Its own note is found again instead of joined by another.
    assert _first_note.write_first_note(tmp_path) == written
