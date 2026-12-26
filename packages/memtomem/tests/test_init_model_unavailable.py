"""``mm init`` when the semantic search model cannot be downloaded.

With the recommended preset the wizard saved a model nobody could load and
printed "Setup complete!"; every add and search then failed, keyword search
included, because the E5 tokenizer is needed at startup.
"""

from __future__ import annotations

import errno
import http.server
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from _subprocess_env import subprocess_env

from memtomem.cli import _model_check, _setup_state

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
    assert "'mm setup'" in result.output
    assert _config(home)["embedding"]["provider"] == "none"
    pending = _setup_state.read_setup_state()["pending_model"]
    assert (pending["provider"], pending["model"], pending["dimension"]) == (
        "onnx",
        "multilingual-e5-small",
        384,
    )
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


def _after_the_check(monkeypatch: pytest.MonkeyPatch, act: Callable[[], None]) -> None:
    """Run *act* in another connection once the store's stamp has been read."""
    from memtomem.storage.sqlite_backend import SqliteBackend

    real = SqliteBackend.read_embedding_stamp_fresh
    done: list[bool] = []

    async def then_act(self: SqliteBackend) -> dict:
        stamp = await real(self)
        if not done:
            done.append(True)
            with ThreadPoolExecutor(1) as other:
                other.submit(act).result()
        return stamp

    monkeypatch.setattr(SqliteBackend, "read_embedding_stamp_fresh", then_act)


def test_a_store_filled_while_init_looks_at_it_is_not_reset(
    home: Path, monkeypatch: pytest.MonkeyPatch, offline_embedder: None
) -> None:
    """An agent's server stores a memory after init found the store empty."""
    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store()
    before = (home / ".memtomem/config.json").read_bytes()
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
    with monkeypatch.context() as patch:
        _after_the_check(patch, lambda: _create_store(with_chunk=True))
        result = store.init("--preset", "english")

    assert result.exit_code == 1
    assert "'mm init' again to keep that model" in result.output
    assert (home / ".memtomem/config.json").read_bytes() == before
    assert "pending_model" not in _setup_state.read_setup_state()
    assert _store_state() == (None, {"total": 1, "with_dense": 1})
    added = _mm("add", "purple walrus deploys")
    assert added.exit_code == 0, added.output

    again = store.init("--provider", "onnx", "--model", "bge-m3")

    assert again.exit_code == 0, again.output
    assert "its settings are kept" in again.output


class Killed(BaseException):
    pass


def _broken_save(error: BaseException, *, saved: bool) -> Callable[..., None]:
    from memtomem.config import _atomic_write_json

    def save(path: Path, data: dict) -> None:
        if saved:
            _atomic_write_json(path, data)
        raise error

    return save


def test_a_full_disk_leaves_the_settings_and_the_store_as_they_were(
    home: Path, monkeypatch: pytest.MonkeyPatch, offline_embedder: None
) -> None:
    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store()
    before = (home / ".memtomem/config.json").read_bytes()
    monkeypatch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
    with monkeypatch.context() as patch:
        full = OSError(errno.ENOSPC, "No space left on device")
        patch.setattr("memtomem.config._atomic_write_json", _broken_save(full, saved=False))
        result = store.init("--preset", "english")

    assert result.exit_code == 1
    assert "No space left on device" in result.output and "again" in result.output
    assert (home / ".memtomem/config.json").read_bytes() == before
    assert _store_state()[0] is None
    assert _mm("add", "purple walrus deploys").exit_code == 0


@pytest.mark.parametrize("loads", [True, False])
def test_setup_repairs_an_init_killed_between_the_settings_and_the_store(
    home: Path, monkeypatch: pytest.MonkeyPatch, offline_embedder: None, loads: bool
) -> None:
    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store()
    with monkeypatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        patch.setattr("memtomem.config._atomic_write_json", _broken_save(Killed(), saved=True))
        with pytest.raises(Killed):
            store.init("--provider", "onnx", "--model", "bge-m3")
    assert _config(home)["embedding"]["provider"] == "none"
    assert _store_state()[0] is not None
    refused = _mm("add", "purple walrus deploys")
    assert "0 chunks indexed" in refused.output and "embedding-reset" in refused.output

    monkeypatch.setattr(
        _model_check, "local_model_problem", lambda *_a, **_k: None if loads else BLOCKED
    )
    result = _mm("setup", "--no-agents")

    assert result.exit_code == 0, result.output
    assert _config(home)["embedding"]["provider"] == ("onnx" if loads else "none")
    assert _store_state()[0] is None
    added = _mm("add", "orange heron sings")
    assert added.exit_code == 0 and "0 chunks" not in added.output
    # What was added in between is found too.
    assert "purple walrus deploys" in _mm("search", "walrus").output


def test_a_store_with_dense_chunks_keeps_its_model(home: Path) -> None:
    store = Store(home)
    assert store.init("--provider", "onnx", "--model", "bge-m3").exit_code == 0
    _create_store(with_chunk=True)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        result = store.init("--provider", "onnx", "--model", "bge-m3")

    assert result.exit_code == 0, result.output
    assert "This store already uses a semantic search model" in result.output
    assert _config(home)["embedding"]["model"] == "bge-m3"
    assert "pending_model" not in _setup_state.read_setup_state()


def test_a_later_successful_init_clears_the_pending_model(home: Path) -> None:
    store = Store(home)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_model_check, "local_model_problem", lambda *_a, **_k: BLOCKED)
        store.init("--preset", "english")
    assert _setup_state.setup_state_path().exists()

    store.init("--preset", "minimal")

    assert not _setup_state.setup_state_path().exists()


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
