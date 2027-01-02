"""``mm setup``: one command, no questions, and a real memory found at the end."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from memtomem.cli import _agent_connect, _first_note, _model_check
from memtomem.cli._agent_connect import Agent, Outcome
from memtomem.cli._setup_state import read_setup_state

from .test_init_embedding_switch_next_steps import (
    _store_state,
    offline_embedder as offline_embedder,
)
from .test_init_fts_tokenizer_rebuild import _mm, home as home, onnx_extra as onnx_extra

from .test_init_model_unavailable import printed_commands

BLOCKED = "the model host answered HTTP 403"


@pytest.fixture(autouse=True)
def no_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_agent_connect, "AGENTS", (_agent("none", Outcome("missing")),))


def _agent(key: str, outcome: Outcome) -> Agent:
    return Agent(key, key.title(), lambda: outcome.status != "missing", lambda: outcome)


def _files(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and ".db" not in path.name and path.suffix != ".lock"
    }


def _setup(*args: str):
    return _mm("setup", "--preset", "minimal", *args)


def test_an_empty_machine_ends_with_a_note_it_can_find(home: Path) -> None:
    result = _setup()

    assert result.exit_code == 0, result.output
    note = home / "memories" / _first_note.FIRST_NOTE_NAME
    assert "was installed on this computer on" in note.read_text(encoding="utf-8")
    assert str(note) in result.output
    assert "None  not installed" in result.output


def test_a_second_run_changes_nothing(home: Path) -> None:
    _setup()
    before = _files(home)

    result = _mm("setup")

    assert result.exit_code == 0, result.output
    assert "Store: already set up." in result.output
    assert _files(home) == before


def test_agent_memory_files_are_indexed_instead_of_a_first_note(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = home / ".claude/projects/p/memory"
    memory.mkdir(parents=True)
    (memory / "db.md").write_text(
        "---\nname: db\n---\nThe staging password rotates on Tuesday.\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "memtomem.config._detect_provider_dirs",
        lambda: {"claude-memory": [memory], "claude-plans": [], "codex": []},
    )

    result = _setup()

    assert result.exit_code == 0, result.output
    assert 'searched for "The staging password rotates on"' in result.output
    assert not (home / "memories" / _first_note.FIRST_NOTE_NAME).exists()


def test_a_folder_without_markdown_is_indexed_too(home: Path) -> None:
    memories = home / "memories"
    memories.mkdir()
    (memories / "facts.json").write_text('{"kettle": "whistles at noon"}', encoding="utf-8")

    result = _setup()

    assert result.exit_code == 0, result.output
    assert "Memories: indexed 1 files" in result.output
    assert not (memories / _first_note.FIRST_NOTE_NAME).exists()


def test_setup_in_a_terminal_asks_nothing(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem.cli import init_cmd

    memories = home / "memories"
    memories.mkdir()
    (memories / "a.md").write_text("The kettle whistles.\n", encoding="utf-8")
    monkeypatch.setattr(init_cmd.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(init_cmd.click, "confirm", lambda *_a, **_k: pytest.fail("asked"))
    state = {"non_interactive": True, "provider": "none"}

    assert init_cmd._maybe_seed_initial_index([memories], state) is False


def test_a_secret_only_folder_still_ends_with_a_memory(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memories = home / "memories"
    memories.mkdir()
    (memories / "k.md").write_text("key " + "AKIA" + "IOSFODNN7EXAMPLE\n", encoding="utf-8")

    result = _setup()

    assert result.exit_code == 0, result.output
    assert "look like they hold a secret" in result.output
    assert "a first note was written" in result.output


def test_an_empty_note_still_ends_with_a_memory(home: Path) -> None:
    memories = home / "memories"
    memories.mkdir()
    (memories / "a.md").write_text("", encoding="utf-8")

    result = _setup()

    assert result.exit_code == 0, result.output
    assert "a first note was written" in result.output


def test_a_search_that_finds_nothing_exits_nonzero(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.search.pipeline import SearchPipeline

    asked: list[str] = []

    async def nothing(_self: object, query: str, **_kwargs: object) -> tuple[list, None]:
        asked.append(query)
        return [], None

    monkeypatch.setattr(SearchPipeline, "search", nothing)

    result = _setup()

    assert result.exit_code == 1
    assert asked and all("memtomem" in query for query in asked)
    assert "found no memory" in result.output


def test_a_store_an_agent_plugin_created_keeps_its_directory(home: Path) -> None:
    """A plugin's server runs on built-in defaults and writes no config.json."""
    _setup("--memory-dir", "~/.memtomem/memories")
    (home / ".memtomem/config.json").unlink()

    result = _mm("setup")

    assert result.exit_code == 0, result.output
    config = json.loads((home / ".memtomem/config.json").read_text(encoding="utf-8"))
    assert config["indexing"]["memory_dirs"] == ["~/.memtomem/memories"]
    assert config["embedding"]["provider"] == "none"
    assert "already indexed" in result.output


@pytest.mark.usefixtures("onnx_extra")
def test_a_store_without_settings_keeps_its_model_and_directory_over_the_flags(
    home: Path, offline_embedder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: None)
    _setup("--memory-dir", "~/.memtomem/memories")
    (home / ".memtomem/config.json").unlink()

    result = _mm("setup", "--preset", "english", "--memory-dir", "~/other")

    assert result.exit_code == 0, result.output
    assert "were not applied" in result.output
    config = json.loads((home / ".memtomem/config.json").read_text(encoding="utf-8"))
    assert config["embedding"]["provider"] == "none"
    assert config["indexing"]["memory_dirs"] == ["~/.memtomem/memories"]
    assert _mm("add", "purple walrus").exit_code == 0


def test_a_store_with_vectors_but_no_settings_is_left_alone(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup()
    (home / ".memtomem/config.json").unlink()
    monkeypatch.setattr(
        _model_check, "model_of_stored_vectors", lambda _db: ("onnx", "multilingual-e5-small")
    )

    result = _mm("setup")

    assert result.exit_code == 1
    assert "holds vectors of onnx/multilingual-e5-small" in result.output
    assert not (home / ".memtomem/config.json").exists()


def test_a_model_mismatch_is_not_reported_as_success(home: Path, offline_embedder: None) -> None:
    _setup()
    path = home / ".memtomem/config.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    config["embedding"] = {"provider": "onnx", "model": "bge-m3", "dimension": 1024}
    path.write_text(json.dumps(config), encoding="utf-8")

    result = _mm("setup")

    assert result.exit_code == 1
    assert "mm embedding-reset --mode status" in result.output


def test_an_interrupted_first_indexing_is_finished_by_the_next_run(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.cli import _index_progress

    memories = home / "memories"
    memories.mkdir()
    (memories / "a.md").write_text("The kettle whistles.\n", encoding="utf-8")
    real = _index_progress.run_with_progress

    async def interrupted(paths, **kwargs):
        await real([memories / "a.md"], **kwargs)
        (memories / "b.md").write_text("The walrus is purple.\n", encoding="utf-8")
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_index_progress, "run_with_progress", interrupted)
        assert _setup().exit_code == 1
    assert "purple" not in _mm("search", "walrus").output

    result = _mm("setup")

    assert result.exit_code == 0, result.output
    assert "purple" in _mm("search", "walrus").output


def test_fragment_only_settings_are_not_replaced(home: Path) -> None:
    fragments = home / ".memtomem/config.d"
    fragments.mkdir(parents=True)
    (fragments / "a.json").write_text('{"search": {"default_top_k": 5}}', encoding="utf-8")

    result = _mm("setup")

    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    assert not (home / ".memtomem/config.json").exists()


# ── A model that could not be downloaded ──────────────────────────────


@pytest.mark.usefixtures("onnx_extra")
def test_a_blocked_model_ends_with_keyword_search_and_the_commands_for_later(
    home: Path, offline_embedder: None
) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        result = _mm("setup", "--preset", "english")
    assert result.exit_code == 0, result.output
    assert "Store: created, with keyword search." in result.output
    assert "Check: searched for" in result.output
    assert f"Semantic search is off: {BLOCKED}." in result.output
    commands = printed_commands(result.output)
    assert commands[0] == ["init", "--non-interactive", "--preset", "english"]

    again = _mm("setup")

    assert again.exit_code == 0, again.output
    assert json.loads((home / ".memtomem/config.json").read_text())["embedding"]["model"] == ""
    # The offline embedder stands in for BGE-M3 only.
    commands[0] += ["--model", "bge-m3"]
    for command in commands:
        done = _mm(*command, input="y\n")
        assert done.exit_code == 0, (command, done.output)
    assert _store_state() == (None, {"total": 1, "with_dense": 1})


# ── Agents ────────────────────────────────────────────────────────────


def test_one_line_per_agent_and_a_failure_does_not_fail_the_setup(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = (
        _agent("one", Outcome("connected", undo={"kind": "claude-plugin"})),
        _agent("two", Outcome("already")),
        _agent("three", Outcome("missing")),
        _agent("four", Outcome("failed", "no network. Run: four add")),
    )
    monkeypatch.setattr(_agent_connect, "AGENTS", agents)

    result = _setup()

    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    start = lines.index("Agents:")
    assert [" ".join(line.split()) for line in lines[start + 1 : start + 5]] == [
        "One connected",
        "Two already connected",
        "Three not installed",
        "Four failed: no network. Run: four add.",
    ]
    assert read_setup_state()["agents"] == {"one": {"kind": "claude-plugin"}}


def test_undo_says_what_it_removed_and_what_is_left_to_run(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (home / ".cursor").mkdir()
    agents = (
        Agent("cursor", "Cursor", lambda: True, _agent_connect._connect_cursor),
        _agent("claude", Outcome("connected", undo={"kind": "claude-plugin"})),
    )
    monkeypatch.setattr(_agent_connect, "AGENTS", agents)
    _setup()
    notes = _files(home / "memories")
    monkeypatch.setattr(_agent_connect, "_run", lambda *_a, **_k: pytest.fail("ran a command"))

    result = _mm("setup", "--undo")

    assert result.exit_code == 0, result.output
    assert 'Cursor: removed the "memtomem" entry from' in result.output
    assert "Claude: claude plugin uninstall memtomem@memtomem" in result.output
    assert read_setup_state()["agents"] == {"claude": {"kind": "claude-plugin"}}
    assert _files(home / "memories") == notes


def test_undo_that_leaves_an_entry_fails_and_keeps_its_record(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cursor = Agent("cursor", "Cursor", lambda: True, _agent_connect._connect_cursor)
    monkeypatch.setattr(_agent_connect, "AGENTS", (cursor,))
    _setup()
    path = home / ".cursor/mcp.json"
    path.write_text(path.read_text(encoding="utf-8").replace("-m", "-X"), encoding="utf-8")

    result = _mm("setup", "--undo")

    assert result.exit_code == 1
    assert "edited since" in result.output
    assert set(read_setup_state()["agents"]) == {"cursor"}


def test_undo_with_nothing_recorded(home: Path) -> None:
    result = _mm("setup", "--undo")

    assert result.exit_code == 0
    assert "Nothing to undo" in result.output


def test_no_agents_leaves_them_alone(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_agent_connect, "connect", lambda _agent: pytest.fail("connected"))

    assert _setup("--no-agents").exit_code == 0
