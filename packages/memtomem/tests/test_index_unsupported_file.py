"""``mm index`` / ``mem_index`` on a file the indexer takes nothing from.

A file named directly is walked whatever its extension, so an unsupported one
used to print ``Indexed 1 file(s)`` and exit 0 while nothing was searchable.
"""

from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import _bootstrap, cli
from memtomem.cli.indexing import _IndexingStatsError, _make_indexer
from memtomem.server.tools import indexing as indexing_tool

from .helpers import set_home


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    set_home(monkeypatch, home)
    monkeypatch.setattr(_bootstrap, "_CONFIG_PATH", home / ".memtomem" / "config.json")
    result = CliRunner().invoke(cli, ["init", "--non-interactive", "--mcp", "skip"])
    assert result.exit_code == 0, result.output
    return home


def test_unsupported_file_is_reported_and_exits_nonzero(home: Path) -> None:
    file = home / "notes.jsonl"
    file.write_text('{"text": "purple walrus"}\n', encoding="utf-8")

    result = CliRunner().invoke(cli, ["index", str(file)])

    assert result.exit_code == 1
    assert "Not indexed: memtomem does not index .jsonl files" in result.stderr
    assert "Indexed 1 file(s)" not in result.output


def test_the_opt_in_the_message_names_makes_the_file_searchable(home: Path) -> None:
    file = home / "notes.jsonl"
    file.write_text('{"text": "purple walrus"}\n', encoding="utf-8")
    runner = CliRunner()
    assert "indexing.supported_extensions" in runner.invoke(cli, ["index", str(file)]).stderr

    runner.invoke(cli, ["config", "set", "indexing.supported_extensions", '[".md", ".jsonl"]'])

    assert runner.invoke(cli, ["index", str(file)]).exit_code == 0
    assert "purple walrus" in runner.invoke(cli, ["search", "walrus"]).stdout


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("q.sql", "-- purple walrus\nCREATE TABLE walrus (id INT);\n"),
        ("guide.rst", "Walrus\n======\n\nThe purple walrus sleeps.\n"),
    ],
)
def test_a_type_a_walk_skips_but_a_chunker_takes_is_indexed(
    home: Path, name: str, text: str
) -> None:
    """The default discovery extensions do not decide about a file named directly."""
    file = home / name
    file.write_text(text, encoding="utf-8")
    runner = CliRunner()

    result = runner.invoke(cli, ["index", str(file)])

    assert result.exit_code == 0, result.output
    assert "Indexed 1 file(s)" in result.stdout
    assert name in runner.invoke(cli, ["search", "walrus"]).stdout


def test_never_indexed_extension_gets_no_opt_in_advice(home: Path) -> None:
    file = home / "poetry.lock"
    file.write_text("x", encoding="utf-8")

    result = CliRunner().invoke(cli, ["index", str(file)])

    assert result.exit_code == 1
    assert "indexing.supported_extensions" not in result.stderr


def test_supported_file_and_directory_are_unaffected(home: Path) -> None:
    (home / "notes").mkdir()
    (home / "notes" / "a.md").write_text("# a\n\nhello\n", encoding="utf-8")
    (home / "notes" / "b.jsonl").write_text("{}\n", encoding="utf-8")

    for target in (home / "notes" / "a.md", home / "notes"):
        result = CliRunner().invoke(cli, ["index", str(target)])
        assert result.exit_code == 0, result.output
        assert "Indexed 1 file(s)" in result.stdout


@pytest.mark.parametrize(
    ("name", "text", "outcome"),
    [("notes.jsonl", "{}\n", "skipped"), ("q.sql", "CREATE TABLE t (id INT);\n", "indexed")],
)
async def test_debounce_drain_calls_it_skipped(
    components, memory_dir: Path, name: str, text: str, outcome: str
) -> None:
    file = memory_dir / name
    file.write_text(text, encoding="utf-8")

    assert await _make_indexer(components)(str(file), None, False) == outcome


@pytest.fixture
def mem_index_app(components, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def write_in_flight():
        yield

    app = SimpleNamespace(
        index_engine=components.index_engine,
        search_pipeline=components.search_pipeline,
        storage=components.storage,
        write_in_flight=write_in_flight,
    )
    monkeypatch.setattr(indexing_tool, "_get_app_initialized", AsyncMock(return_value=app))
    monkeypatch.setattr(
        indexing_tool,
        "capture_session_and_namespace_split",
        AsyncMock(return_value=(None, None, None)),
    )
    monkeypatch.setattr(indexing_tool, "record_write_provenance", AsyncMock())


@pytest.mark.usefixtures("mem_index_app")
async def test_mem_index_reports_an_error(memory_dir: Path) -> None:
    file = memory_dir / "notes.jsonl"
    file.write_text("{}\n", encoding="utf-8")

    out = await indexing_tool.mem_index(path=str(file))

    assert out.startswith("Error: Not indexed: memtomem does not index .jsonl files")


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    from memtomem.indexing import engine

    def refuse(*_args: object, **_kwargs: object) -> bytes:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(engine, "_read_source_bytes", refuse)


@pytest.mark.usefixtures("unreadable")
@pytest.mark.parametrize("target", ["notes/a.md", "notes"])
def test_a_file_that_cannot_be_read_is_not_reported_as_indexed(home: Path, target: str) -> None:
    (home / "notes").mkdir()
    (home / "notes" / "a.md").write_text("# a\n\nhello\n", encoding="utf-8")

    result = CliRunner().invoke(cli, ["index", str(home / target)])

    assert result.exit_code == 1
    assert "a.md: cannot be read (Permission denied)" in result.output


@pytest.mark.usefixtures("mem_index_app", "unreadable")
async def test_mem_index_reports_a_file_it_cannot_read(memory_dir: Path) -> None:
    file = memory_dir / "a.md"
    file.write_text("hello\n", encoding="utf-8")

    out = await indexing_tool.mem_index(path=str(file))

    assert out.startswith("Error (retryable): a.md: cannot be read (Permission denied)")
    assert "Indexing complete" not in out


@pytest.mark.usefixtures("mem_index_app")
async def test_mem_index_reports_the_unreadable_file_of_a_folder(
    memory_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.indexing import engine

    real = engine._read_source_bytes

    def refuse(path: Path, *args: object, **kwargs: object):
        if Path(path).name == "locked.md":
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(engine, "_read_source_bytes", refuse)
    (memory_dir / "locked.md").write_text("hello\n", encoding="utf-8")
    (memory_dir / "open.md").write_text("hello\n", encoding="utf-8")

    out = await indexing_tool.mem_index(path=str(memory_dir))

    assert "- Indexed: 1" in out
    assert "locked.md: cannot be read (Permission denied)" in out


@pytest.mark.usefixtures("unreadable")
async def test_debounce_drain_retries_a_file_that_cannot_be_read(
    components, memory_dir: Path
) -> None:
    file = memory_dir / "a.md"
    file.write_text("hello\n", encoding="utf-8")

    with pytest.raises(_IndexingStatsError, match="cannot be read") as caught:
        await _make_indexer(components)(str(file), None, False)

    assert caught.value.retryable


async def test_a_queued_folder_waits_for_its_unreadable_file_beside_a_failing_one(
    components, memory_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from memtomem.indexing import engine
    from memtomem.indexing.debounce import drain_all, enqueue

    real = engine._read_source_bytes

    def refuse(path: Path, *args: object, **kwargs: object):
        if Path(path).name == "locked.md":
            raise PermissionError(errno.EACCES, "Permission denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(engine, "_read_source_bytes", refuse)
    folder = memory_dir / "queued"
    folder.mkdir()
    (folder / "locked.md").write_text("hello\n", encoding="utf-8")
    (folder / "secret.md").write_text("password=" + "hunter2hunter2hunter2\n", encoding="utf-8")
    queue = memory_dir.parent / "queue.json"
    enqueue(str(folder), queue_file=queue)

    result = await drain_all(indexer=_make_indexer(components), queue_file=queue)

    assert result.dropped == []
    assert result.remaining == 1
    [(_path, message)] = result.retryable_errors
    assert "locked.md: cannot be read" in message and "redaction_blocked" in message
