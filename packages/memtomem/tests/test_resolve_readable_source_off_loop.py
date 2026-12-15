"""Filesystem checks in ``resolve_readable_source`` and ``/api/sources/content`` stay off the loop (#3094).

A slow or stalled mount in any path resolution, stat, symlink check or file read
must run in a worker thread so concurrent web requests continue while it waits.
The storage gates (``find_source_key``, ``source_hidden``,
``source_has_redacted_chunks``) stay awaited on the event loop in the same order.

Each concurrency test gates a single filesystem call with a ``threading.Event``
rather than sleeping: if a regression calls it on the event loop thread, the
probe records the mistake and returns immediately instead of hanging the test.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.storage import sqlite_backend, sqlite_visibility
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured
from memtomem.web.routes import sources as sources_routes

FRONTMATTER_NOTE = "---\ntags: [alpha]\n---\n\n# Note\n\nBody text.\n"


def _web_app(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.state.project_root = None
    app.dependency_overrides[require_configured] = lambda: None
    return app


async def _index(comp, source: Path, text: str = FRONTMATTER_NOTE):
    source.write_text(text, encoding="utf-8")
    stats = await comp.index_engine.index_file(source, ingress_guarded=True)
    assert not stats.errors
    chunks = await comp.storage.list_chunks_by_source(source)
    assert chunks
    return min(chunks, key=lambda c: c.metadata.start_line)


class _OffLoopGate:
    """Block the *target_call*-th matching filesystem call until released."""

    def __init__(self, loop: asyncio.AbstractEventLoop, target_call: int = 1) -> None:
        self._loop = loop
        self._loop_thread = threading.current_thread()
        self._target_call = target_call
        self._lock = threading.Lock()
        self.calls = 0
        self.on_loop_calls = 0
        self.entered = asyncio.Event()
        self.release = threading.Event()

    def pause_if_target(self) -> None:
        with self._lock:
            self.calls += 1
            call_num = self.calls
            if threading.current_thread() is self._loop_thread:
                self.on_loop_calls += 1
        if call_num != self._target_call:
            return
        if threading.current_thread() is self._loop_thread:
            # Running on the event loop thread: do not wait for a release that
            # can never be scheduled while the loop is blocked.
            self.entered.set()
            return
        self._loop.call_soon_threadsafe(self.entered.set)
        assert self.release.wait(timeout=5.0), "gate was never released"


async def _assert_other_request_completes_while_blocked(
    comp,
    chunk,
    gate: _OffLoopGate,
    target_url: str,
    target_params: dict[str, str] | None = None,
) -> dict:
    app = _web_app(comp)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        target_task = asyncio.create_task(client.get(target_url, params=target_params))
        try:
            await asyncio.wait_for(gate.entered.wait(), timeout=5.0)
            assert gate.on_loop_calls == 0, (
                "filesystem check ran on the event loop thread instead of a worker thread"
            )
            assert not target_task.done(), "target request should still be paused at the fs gate"

            other = await client.get(f"/api/chunks/{chunk.id}")
            assert other.status_code == 200, other.text
            assert not target_task.done(), (
                "concurrent request must finish while the target is blocked on disk"
            )
        finally:
            gate.release.set()

        resp = await asyncio.wait_for(target_task, timeout=5.0)
    assert resp.status_code == 200, resp.text
    assert gate.calls >= gate._target_call
    assert gate.on_loop_calls == 0
    return resp.json()


def _install_stage_gate(comp, monkeypatch, source: Path, stage: str, gate: _OffLoopGate) -> None:
    resolved_source = source.resolve()

    def _matches(p: Path | str) -> bool:
        return Path(p) in (source, resolved_source)

    if stage in ("norm_path_key", "norm_path_hidden"):
        real = sources_routes.norm_path

        def _wrapped_norm_path(p: Path) -> str:
            if _matches(p):
                gate.pause_if_target()
            return real(p)

        monkeypatch.setattr(sources_routes, "norm_path", _wrapped_norm_path)
    elif stage == "caller_is_symlink":
        real = Path.is_symlink

        def _wrapped_is_symlink(self: Path) -> bool:
            if _matches(self):
                gate.pause_if_target()
            return real(self)

        monkeypatch.setattr(Path, "is_symlink", _wrapped_is_symlink)
    elif stage == "resolved_is_symlink":
        past_hidden = False
        real_hidden = sqlite_visibility.source_hidden
        real_is_symlink = Path.is_symlink

        async def _after_hidden(storage, path: Path) -> bool:
            nonlocal past_hidden
            result = await real_hidden(storage, path)
            past_hidden = True
            return result

        def _wrapped_resolved_is_symlink(self: Path) -> bool:
            if past_hidden and _matches(self):
                gate.pause_if_target()
            return real_is_symlink(self)

        monkeypatch.setattr(sqlite_visibility, "source_hidden", _after_hidden)
        monkeypatch.setattr(Path, "is_symlink", _wrapped_resolved_is_symlink)
    elif stage == "is_file":
        real = Path.is_file

        def _wrapped_is_file(self: Path) -> bool:
            if _matches(self):
                gate.pause_if_target()
            return real(self)

        monkeypatch.setattr(Path, "is_file", _wrapped_is_file)
    elif stage == "redacted_norm_path":
        real = sqlite_backend.norm_path

        def _wrapped_backend_norm_path(p: Path) -> str:
            if _matches(p):
                gate.pause_if_target()
            return real(p)

        monkeypatch.setattr(sqlite_backend, "norm_path", _wrapped_backend_norm_path)
    elif stage == "stat_size":
        past_mask = False
        real_redacted = comp.storage.source_has_redacted_chunks
        real_stat = Path.stat

        async def _after_mask(path: Path) -> bool:
            nonlocal past_mask
            result = await real_redacted(path)
            past_mask = True
            return result

        def _wrapped_stat(self: Path, *, follow_symlinks: bool = True):
            if past_mask and _matches(self):
                gate.pause_if_target()
            return real_stat(self, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(comp.storage, "source_has_redacted_chunks", _after_mask)
        monkeypatch.setattr(Path, "stat", _wrapped_stat)
    elif stage == "content_read":
        real = sources_routes.read_resolved_source

        def _wrapped_read(p: Path) -> bytes:
            if _matches(p):
                gate.pause_if_target()
            return real(p)

        monkeypatch.setattr(sources_routes, "read_resolved_source", _wrapped_read)
    else:
        raise ValueError(f"unknown stage: {stage}")


@pytest.mark.parametrize(
    ("stage", "target_call"),
    [
        ("norm_path_key", 1),
        ("caller_is_symlink", 1),
        ("norm_path_hidden", 2),
        ("is_file", 1),
        ("resolved_is_symlink", 1),
        ("redacted_norm_path", 1),
        ("stat_size", 1),
        ("content_read", 1),
    ],
)
async def test_every_filesystem_stage_runs_off_the_event_loop(
    bm25_only_components, monkeypatch, stage, target_call
):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunk = await _index(comp, source)

    gate = _OffLoopGate(asyncio.get_running_loop(), target_call=target_call)
    _install_stage_gate(comp, monkeypatch, source, stage, gate)

    body = await _assert_other_request_completes_while_blocked(
        comp,
        chunk,
        gate,
        "/api/sources/content",
        target_params={"path": str(source)},
    )
    assert body["content"] == FRONTMATTER_NOTE


@pytest.mark.parametrize("route", ["content", "chunk_source", "chunk_frontmatter"])
async def test_all_three_routes_stay_non_blocking_during_resolver_fs_checks(
    bm25_only_components, monkeypatch, route
):
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    chunk = await _index(comp, source)

    gate = _OffLoopGate(asyncio.get_running_loop(), target_call=1)
    _install_stage_gate(comp, monkeypatch, source, "norm_path_key", gate)

    if route == "content":
        url, params = "/api/sources/content", {"path": str(source)}
    elif route == "chunk_source":
        url, params = f"/api/chunks/{chunk.id}/source", None
    else:
        url, params = f"/api/chunks/{chunk.id}/frontmatter", None

    body = await _assert_other_request_completes_while_blocked(
        comp, chunk, gate, url, target_params=params
    )
    if route == "content":
        assert body["content"] == FRONTMATTER_NOTE
    elif route == "chunk_source":
        assert "Body text." in body["text"]
    else:
        assert body == {"leading": True}


async def test_storage_gates_stay_on_event_loop_in_exact_order(bm25_only_components, monkeypatch):
    """Storage gates remain awaited on the event loop; fs phases stay off-loop, in order."""
    comp, mem_dir = bm25_only_components
    source = mem_dir / "note.md"
    await _index(comp, source)

    loop_thread = threading.current_thread()
    events: list[tuple[str, bool]] = []

    real_find = comp.storage.find_source_key
    real_hidden = sqlite_visibility.source_hidden
    real_redacted = comp.storage.source_has_redacted_chunks
    real_resolve_paths = sources_routes._resolve_source_paths
    real_check_regular = sources_routes._check_regular_source_file
    real_check_size = sources_routes._check_source_file_size
    real_read = sources_routes.read_resolved_source

    async def _find(spelling: str):
        events.append(("find_source_key", threading.current_thread() is loop_thread))
        return await real_find(spelling)

    def _resolve_paths(key: Path, raw_path: str):
        events.append(("resolve_paths", threading.current_thread() is loop_thread))
        return real_resolve_paths(key, raw_path)

    async def _hidden(storage, path: Path):
        events.append(("source_hidden", threading.current_thread() is loop_thread))
        return await real_hidden(storage, path)

    def _check_regular(request_path: Path):
        events.append(("check_regular", threading.current_thread() is loop_thread))
        return real_check_regular(request_path)

    async def _redacted(request_path: Path):
        events.append(("source_has_redacted_chunks", threading.current_thread() is loop_thread))
        return await real_redacted(request_path)

    def _check_size(request_path: Path):
        events.append(("check_size", threading.current_thread() is loop_thread))
        return real_check_size(request_path)

    def _read(request_path: Path):
        events.append(("read_resolved_source", threading.current_thread() is loop_thread))
        return real_read(request_path)

    monkeypatch.setattr(comp.storage, "find_source_key", _find)
    monkeypatch.setattr(sources_routes, "_resolve_source_paths", _resolve_paths)
    monkeypatch.setattr(sqlite_visibility, "source_hidden", _hidden)
    monkeypatch.setattr(sources_routes, "_check_regular_source_file", _check_regular)
    monkeypatch.setattr(comp.storage, "source_has_redacted_chunks", _redacted)
    monkeypatch.setattr(sources_routes, "_check_source_file_size", _check_size)
    monkeypatch.setattr(sources_routes, "read_resolved_source", _read)

    async with AsyncClient(transport=ASGITransport(app=_web_app(comp)), base_url="http://t") as c:
        resp = await c.get("/api/sources/content", params={"path": str(source)})

    assert resp.status_code == 200, resp.text
    assert events == [
        ("find_source_key", True),
        ("resolve_paths", False),
        ("source_hidden", True),
        ("check_regular", False),
        ("source_has_redacted_chunks", True),
        ("check_size", False),
        ("read_resolved_source", False),
    ]
