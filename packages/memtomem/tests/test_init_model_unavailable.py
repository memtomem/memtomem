"""``mm init`` when the semantic search model cannot be downloaded.

With the recommended preset the wizard saved a model nobody could load and
printed "Setup complete!"; every add and search then failed, keyword search
included, because the E5 tokenizer is needed at startup.
"""

from __future__ import annotations

import http.server
import json
import os
import shlex
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from _subprocess_env import subprocess_env

from memtomem.cli import _model_check

from .test_init_embedding_switch_next_steps import (
    _store_state,
    offline_embedder as offline_embedder,
)
from .test_init_fts_tokenizer_rebuild import Store, _mm, home as home, onnx_extra as onnx_extra

pytestmark = pytest.mark.usefixtures("onnx_extra")

BLOCKED = "the model host answered HTTP 403"


@pytest.fixture
def blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)


def _config(home: Path) -> dict:
    return json.loads((home / ".memtomem" / "config.json").read_text(encoding="utf-8"))


def _round_trip(store: Store) -> None:
    added = _mm("add", "purple walrus deploys")
    assert added.exit_code == 0, added.output
    found = _mm("search", "walrus")
    assert found.exit_code == 0, found.output
    assert "purple walrus deploys" in found.output


def test_blocked_model_leaves_a_working_keyword_store(home: Path, blocked: None) -> None:
    store = Store(home)

    result = store.init("--preset", "english")

    assert result.exit_code == 0, result.output
    assert "Setup complete!" not in result.output
    assert f"Semantic search is off: {BLOCKED}." in result.output
    assert _config(home)["embedding"]["provider"] == "none"
    _round_trip(store)
    mismatch, _coverage = _store_state()
    assert mismatch is None


def test_an_empty_store_stamped_for_the_model_is_restamped(home: Path) -> None:
    """The state 0.8.0 left behind: a dense stamp and no chunks."""
    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        result = store.init("--preset", "english")

    assert result.exit_code == 0, result.output
    _round_trip(store)
    assert _store_state()[0] is None


def printed_commands(output: str) -> list[list[str]]:
    """The arguments of each command printed for turning semantic search on."""
    lines = output.split("run these in order", 1)[1].splitlines()[1:]
    # A shell on Windows keeps the backslashes of a path without quotes.
    return [
        [part.strip("'") for part in shlex.split(line, posix=os.name != "nt")][1:]
        for line in lines
        if line.startswith("    mm ")
    ]


@pytest.mark.parametrize("stop_after", [None, 1, 2, 3])
@pytest.mark.parametrize("notes", [True, False])
def test_the_printed_commands_turn_semantic_search_on(
    home: Path, offline_embedder: None, notes: bool, stop_after: int | None
) -> None:
    """With and without memories, and started over after stopping at any step."""
    store = Store(home)
    options = ("--top-k", "7", "--namespace", "mine", "--auto-ns", "--decay")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        result = store.init("--provider", "onnx", "--model", "bge-m3", *options)
    assert result.exit_code == 0, result.output
    if notes:
        _round_trip(store)
    else:
        _create_store()
    before = _config(home)
    commands = printed_commands(result.output)
    assert [command[0] for command in commands] == ["init", "embedding-reset", "index"]
    assert "--yes" not in commands[1]

    for command in [*commands[: stop_after or 0], *commands]:
        done = _mm(*command, input="y\n")
        assert done.exit_code == 0, (command, done.output)

    after = _config(home)
    assert after.pop("embedding")["model"] == "bge-m3"
    before.pop("embedding")
    assert after == before
    mismatch, coverage = _store_state()
    assert mismatch is None
    assert coverage == {"total": int(notes), "with_dense": int(notes)}
    _round_trip(store)


def test_the_printed_commands_change_nothing_while_the_model_is_blocked(
    home: Path, blocked: None
) -> None:
    store = Store(home)
    commands = printed_commands(store.init("--preset", "english").output)
    _round_trip(store)
    before = _config(home)

    for command in commands:
        done = _mm(*command, input="y\n")
        assert done.exit_code == 0, (command, done.output)

    assert _config(home) == before
    assert "purple walrus deploys" in _mm("search", "walrus").output


def test_a_store_of_another_model_stops_init_before_it_saves(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(home)
    assert store.init("--provider", "ollama", "--model", "bge-m3").exit_code == 0
    _create_store(with_chunk=True)
    before = (home / ".memtomem/config.json").read_bytes()
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)

    result = store.init("--preset", "english")

    assert result.exit_code == 1
    assert "holds vectors of ollama/bge-m3, so no settings were changed" in result.output
    assert (home / ".memtomem/config.json").read_bytes() == before
    assert _store_state() == (None, {"total": 1, "with_dense": 1})


def test_a_store_of_the_same_model_keeps_every_setting(home: Path) -> None:
    store = Store(home)
    options = ("--provider", "onnx", "--model", "bge-m3")
    assert store.init(*options, "--top-k", "7", "--namespace", "mine").exit_code == 0
    _create_store(with_chunk=True)
    before = (home / ".memtomem/config.json").read_bytes()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        result = _mm("init", "--non-interactive", "--db-path", str(store.db), *options)

    assert result.exit_code == 1, result.output
    assert "holds vectors of onnx/bge-m3, so no settings were changed" in result.output
    assert (home / ".memtomem/config.json").read_bytes() == before


def test_no_reset_is_printed_for_another_active_store(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment names a store with vectors; init checked the new default one."""
    dense = Store(home)
    assert dense.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store(with_chunk=True)
    monkeypatch.setenv("MEMTOMEM_STORAGE__SQLITE_PATH", str(dense.db))
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)

    result = _mm("init", "--non-interactive", "--preset", "english", "--mcp", "skip")

    assert result.exit_code == 0, result.output
    assert "Semantic search is off" in result.output
    assert "apply-current" not in result.output
    assert "embedding-reset --mode status" in result.output.split("Semantic search is off")[1]


def test_no_reset_is_printed_once_the_store_holds_vectors(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from memtomem.cli.init_cmd import echo_semantic_search_commands

    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store(with_chunk=True)

    echo_semantic_search_commands(
        {"db_path": str(store.db), "_model_fallback": {"model": "bge-m3", "reason": BLOCKED}}
    )

    out = capsys.readouterr().out
    assert "apply-current" not in out
    assert "embedding-reset --mode status" in out


def test_a_model_chosen_by_the_environment_is_left_alone(
    home: Path, blocked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMTOMEM_EMBEDDING__MODEL", "bge-m3")
    monkeypatch.setenv("MEMTOMEM_EMBEDDING__DIMENSION", "1024")

    result = Store(home).init("--provider", "onnx", "--model", "bge-m3")

    assert result.exit_code == 0, result.output
    assert _config(home)["embedding"]["provider"] == "onnx"


def test_an_environment_that_names_no_model_does_not_stop_the_check(
    home: Path, blocked: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MEMTOMEM_EMBEDDING", '{"onnx_batch_size": 4}')

    result = Store(home).init("--preset", "english")

    assert "Semantic search is off" in result.output
    _round_trip(Store(home))


def _create_store(*, with_chunk: bool = False) -> None:
    """Open the configured store once, as the first command after init does."""
    import asyncio

    from memtomem.cli.config_cmd import _fresh_effective_config
    from memtomem.config import embedding_policy_fingerprint
    from memtomem.models import Chunk, ChunkMetadata
    from memtomem.storage.sqlite_backend import SqliteBackend

    cfg = _fresh_effective_config()
    embedding = cfg.embedding

    async def _open() -> None:
        storage = SqliteBackend(
            cfg.storage,
            dimension=embedding.dimension,
            embedding_provider=embedding.provider,
            embedding_model=embedding.model,
            embedding_policy_fingerprint=embedding_policy_fingerprint(embedding),
            embedding_max_sequence_tokens=embedding.max_sequence_tokens,
        )
        await storage.initialize()
        if with_chunk:
            await storage.upsert_chunks(
                [
                    Chunk(
                        content="kept",
                        metadata=ChunkMetadata(source_file=Path("/x/kept.md")),
                        embedding=[0.1] * embedding.dimension,
                    )
                ]
            )
        await storage.close()

    asyncio.run(_open())


class _Refuse(http.server.BaseHTTPRequestHandler):
    def do_CONNECT(self) -> None:
        self.send_error(403)

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def refusing_proxy() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Refuse)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_real_check_behind_a_refusing_proxy(tmp_path: Path, refusing_proxy: str) -> None:
    """The unpatched check, in a process whose only way out answers 403."""
    home = tmp_path / "home"
    home.mkdir()
    env = subprocess_env(
        {
            **{k: v for k, v in os.environ.items() if not k.startswith(("HF_", "MEMTOMEM_"))},
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HTTPS_PROXY": refusing_proxy,
            "https_proxy": refusing_proxy,
            "NO_PROXY": "",
            "no_proxy": "",
        }
    )

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", "from memtomem.cli import cli; cli()", *args],
            env=env,
            cwd=home,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )

    init = run("init", "--non-interactive", "--preset", "english", "--mcp", "skip")
    assert init.returncode == 0, init.stderr
    assert "keyword search only" in init.stdout
    assert "403" in init.stdout
    added = run("add", "purple walrus deploys")
    assert added.returncode == 0, added.stderr
    assert "purple walrus deploys" in run("search", "walrus").stdout


def test_reason_names_the_cause_without_the_url() -> None:
    from types import SimpleNamespace

    class HubError(Exception):
        response = SimpleNamespace(status_code=403)

    wrapped = RuntimeError("see https://user:secret@host/x")
    wrapped.__cause__ = HubError("https://user:secret@host/x")

    assert _model_check._reason(wrapped) == "the model host answered HTTP 403"


def test_an_unknown_error_is_shown_without_its_addresses() -> None:
    error = ValueError("bad proxy http://user:hunter2@proxy.test:1 for user:hunter2@proxy.test")

    assert _model_check._reason(error) == "ValueError: bad proxy <address> for <address>"
