"""A configured directory that is a symlink loop is an unavailable root, not a crash (#2843).

Python 3.12's ``Path.resolve()`` raises ``RuntimeError("Symlink loop from
'<path>'")`` for a loop; 3.13+ return a path that cannot be opened. The code
that walks the configured roots resolved each one with no handler, so on 3.12 a
single looping entry stopped indexing, ``mm memory doctor`` and the file
watcher for every root, healthy ones included. Those sites now resolve through
``resolve_path``, so 3.12 answers as 3.13 does: the loop is a directory that
does not exist, and the other roots index and diagnose as usual.

``emulate_312_loop_error`` makes every Python raise 3.12's exception for a
non-strict resolution whose result fails ``stat`` with ``ELOOP``. It reproduces
the exception, not 3.12's spelling of the path; on 3.12 the real ``resolve``
raises first. Each loop is built two ways: a link to itself, and a link to
another link that loops (whose resolution leaves the configured spelling).

Not covered here: a looping ``project_memory_dirs`` entry reached through the
project-context lookup or the registration checks. Those judge scope, so they
refuse instead of tolerating the loop (#3987);
``test_looping_project_tier_scope.py`` covers them.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from helpers import StubCtx
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig
from memtomem.indexing import watcher as watcher_module
from memtomem.indexing.engine import _build_exclude_spec, _path_is_excluded
from memtomem.indexing.watcher import FileWatcher
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.server.tools.status_config import mem_status
from memtomem.source_provenance import READ_ONLY_TARGET_DETAIL
from memtomem.storage.sqlite_helpers import resolve_path

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink loops and ELOOP are POSIX behaviour"
)

LOOP_KINDS = ("self", "chained")


@pytest.fixture(autouse=True)
def emulate_312_loop_error(monkeypatch):
    """Raise 3.12's ``RuntimeError`` where a non-strict resolution lands on a loop."""
    real_resolve = Path.resolve

    def _resolve(self, strict=False):
        result = real_resolve(self, strict=strict)
        if not strict:
            try:
                os.stat(result)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise RuntimeError(f"Symlink loop from {str(self)!r}") from None
        return result

    monkeypatch.setattr(Path, "resolve", _resolve)


def _make_loop(path: Path, kind: str) -> None:
    """Turn ``path`` into a loop: ``path -> path``, or ``path -> broken -> broken``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if kind == "self":
            path.symlink_to(path, target_is_directory=True)
        else:
            broken = path.parent / f"{path.name}-broken"
            broken.symlink_to(broken, target_is_directory=True)
            path.symlink_to(broken, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # pragma: no cover - no symlinks
        pytest.skip(f"cannot create a symlink here: {exc}")


def _repair(path: Path, kind: str) -> None:
    """Replace the loop at ``path`` with an ordinary directory."""
    path.unlink()
    if kind == "chained":
        (path.parent / f"{path.name}-broken").unlink()
    path.mkdir()


@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_a_looping_root_does_not_make_a_healthy_file_excluded_or_raise(tmp_path, kind):
    notes, loop = tmp_path / "notes", tmp_path / "looproot"
    notes.mkdir()
    note = notes / "a.md"
    note.write_text("# A\n\nalpha\n", encoding="utf-8")
    _make_loop(loop, kind)

    assert _path_is_excluded(note, [notes, loop], _build_exclude_spec([])) is False


@pytest.mark.parametrize("kind", LOOP_KINDS)
@pytest.mark.parametrize("order", ["loop-last", "loop-first"])
def test_a_secret_beside_a_looping_root_stays_excluded(tmp_path, kind, order):
    """The built-in denylist is matched on the absolute key, which a loop does not remove.

    The exclusion gate once answered "not excluded" for a root it could not
    resolve, and a readable ``id_rsa.md`` under a healthy root was indexed.
    A looping root now adds no key of its own; the file's own keys remain.
    """
    from memtomem.indexing.engine import IndexRoots

    notes, loop = tmp_path / "notes", tmp_path / "looproot"
    notes.mkdir()
    _make_loop(loop, kind)
    roots = [notes, loop] if order == "loop-last" else [loop, notes]
    spec = _build_exclude_spec([])
    for name, excluded in (("id_rsa.md", True), ("creds.pem", True), ("a.md", False)):
        path = notes / name
        path.write_text("x\n", encoding="utf-8")
        assert _path_is_excluded(path, roots, spec) is excluded, name
        assert _path_is_excluded(path, IndexRoots(roots), spec) is excluded, name


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
@pytest.mark.parametrize("field", ["memory_dirs", "project_memory_dirs", "read_only_memory_dirs"])
async def test_the_healthy_root_indexes_and_the_loop_is_a_missing_path(
    bm25_only_components, tmp_path, kind, field
):
    comp, mem_dir = bm25_only_components
    note = mem_dir / "a.md"
    note.write_text("# A\n\nalpha loop note\n", encoding="utf-8")
    loop = tmp_path / "proj" / ".memtomem" / "memories"
    _make_loop(loop, kind)
    indexing = comp.config.indexing
    setattr(indexing, field, [*getattr(indexing, field), loop])
    engine = comp.index_engine

    stats = await engine.index_path(mem_dir)

    assert stats.errors == ()
    chunks = await comp.storage.list_chunks_by_source(note)
    assert any("alpha loop note" in c.content for c in chunks)

    missing = await engine.index_path(loop)
    assert missing.total_files == 0
    assert len(missing.errors) == 1
    assert missing.errors[0].startswith("index path does not exist: ")

    assert engine.discover_indexable_files(loop) == []

    events = [event async for event in engine.index_path_stream(loop)]
    assert events[-1]["type"] == "complete"
    assert events[-1]["total_files"] == 0


def _doctor_config(tmp_path: Path, kind: str, monkeypatch) -> tuple[Mem2MemConfig, Path, Path]:
    """A healthy ``claude-memory`` dir and a looping one, both configured."""
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    healthy = tmp_path / ".claude" / "projects" / "-healthy" / "memory"
    healthy.mkdir(parents=True)
    (healthy / "exists.md").write_text("# Exists\n\nbody\n", encoding="utf-8")
    (healthy / "MEMORY.md").write_text("- [Exists](exists.md) — e\n", encoding="utf-8")
    loop = tmp_path / ".claude" / "projects" / "-loop" / "memory"
    _make_loop(loop, kind)

    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "doctor.db"
    config.indexing.memory_dirs = [healthy, loop]
    import memtomem.cli.memory_doctor_cmd as mod

    monkeypatch.setattr(mod, "_load_config_read_only", lambda: config)
    return config, healthy, loop


@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_doctor_reports_the_loop_as_missing_and_diagnoses_the_healthy_dir(
    tmp_path, monkeypatch, kind
):
    _config, healthy, loop = _doctor_config(tmp_path, kind, monkeypatch)

    result = CliRunner().invoke(cli, ["memory", "doctor", "--json"])

    assert result.exception is None, result.output
    assert result.exit_code == 0, result.output
    dirs = {entry["path"]: entry for entry in json.loads(result.stdout)["dirs"]}
    # The entry is keyed by the resolution, which for a chained loop is the
    # link it loops on. Its index file cannot be read, which is a warning.
    looped = dirs[str(resolve_path(loop))]
    assert looped["exists"] is False
    assert looped["disk_indexable"] == 0
    assert {(f["check"], f["severity"]) for f in looped["findings"]} == {("index_missing", "warn")}
    assert dirs[str(healthy)]["exists"] is True
    assert dirs[str(healthy)]["disk_indexable"] == 1


@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_doctor_path_filter_selects_the_healthy_dir(tmp_path, monkeypatch, kind):
    _config, healthy, loop = _doctor_config(tmp_path, kind, monkeypatch)

    result = CliRunner().invoke(cli, ["memory", "doctor", "--json", str(healthy)])

    assert result.exception is None, result.output
    assert result.exit_code == 0, result.output
    dirs = [entry["path"] for entry in json.loads(result.stdout)["dirs"]]
    assert [path for path in dirs if path != "(database)"] == [str(healthy)]


@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_doctor_fix_writes_nothing_for_the_loop(tmp_path, monkeypatch, kind):
    _config, healthy, loop = _doctor_config(tmp_path, kind, monkeypatch)
    before = sorted(p.name for p in loop.parent.iterdir())
    index_before = (healthy / "MEMORY.md").read_bytes()

    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply"])

    assert result.exception is None, result.output
    assert result.exit_code == 0, result.output
    assert sorted(p.name for p in loop.parent.iterdir()) == before
    assert (healthy / "MEMORY.md").read_bytes() == index_before


def test_doctor_fix_leaves_the_dir_a_loop_resolves_to_alone(tmp_path, monkeypatch):
    """``memory -> memory/../other`` cannot be followed, but resolves to ``other`` (#4434)."""
    _config, healthy, loop = _doctor_config(tmp_path, "self", monkeypatch)
    other = loop.parent / "other"
    other.mkdir()
    index = other / "MEMORY.md"
    index.write_text("- [Dead](gone.md)\n", encoding="utf-8")
    loop.unlink()
    loop.symlink_to(Path(loop.name) / ".." / "other")
    assert resolve_path(loop) == resolve_path(other)

    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply"])

    assert result.exception is None, result.output
    assert index.read_text(encoding="utf-8") == "- [Dead](gone.md)\n"


async def _wait_for_index(components, path: Path, text: str) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 4.0
    while loop.time() < deadline:
        chunks = await components.storage.list_chunks_by_source(path)
        if any(text in chunk.content for chunk in chunks):
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
async def test_the_watcher_starts_on_the_healthy_root_and_picks_up_a_repaired_loop(
    bm25_only_components, tmp_path, monkeypatch, kind
):
    comp, mem_dir = bm25_only_components
    loop = tmp_path / "looproot"
    _make_loop(loop, kind)
    config = comp.config.indexing
    config.memory_dirs = [mem_dir, loop]
    config.watcher_backend = "polling"
    config.watcher_poll_interval_ms = 100
    config.startup_backfill = False
    # Only ``reconfigure`` may bring the repaired root in.
    monkeypatch.setattr(watcher_module, "_WATCH_ROOT_RECHECK_INTERVAL_S", 60)
    watcher = FileWatcher(comp.index_engine, config, debounce_ms=30)

    await watcher.start()
    try:
        assert watcher._observer is not None
        assert [Path(e.watch.path) for e in watcher._observer.emitters] == [mem_dir.resolve()]
        assert watcher._watch_root_ids[str(resolve_path(loop))] is None

        # Reconfigured while the loop is still there: a healthy root added
        # beside it is watched, and the loop is still remembered as absent.
        extra = tmp_path / "extra"
        extra.mkdir()
        config.memory_dirs = [mem_dir, loop, extra]
        await watcher.reconfigure(config)

        watched = sorted(Path(e.watch.path) for e in watcher._observer.emitters)
        assert watched == sorted([mem_dir.resolve(), extra.resolve()])
        assert watcher._watch_root_ids[str(resolve_path(loop))] is None

        _repair(loop, kind)
        await watcher.reconfigure(config)
        await watcher.reconfigure(config)

        watched = sorted(Path(e.watch.path) for e in watcher._observer.emitters)
        assert watched == sorted([mem_dir.resolve(), extra.resolve(), loop.resolve()])
        live = loop / "live.md"
        live.write_text("# Live\n\nwritten after the repair\n", encoding="utf-8")
        assert await _wait_for_index(comp, live, "written after the repair")
    finally:
        await watcher.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
async def test_an_append_beside_a_looping_read_only_root_is_written(
    bm25_only_components, tmp_path, kind
):
    comp, mem_dir = bm25_only_components
    loop = tmp_path / "vault-loop"
    _make_loop(loop, kind)
    # A healthy read-only root inside the writable one. Loading refuses that
    # nesting (``check_read_only_roots_disjoint``); assigned here, it reaches
    # the append's own read-only guard, which is the enforcement.
    vault = mem_dir / "vault"
    vault.mkdir()
    protected = vault / "v.md"
    protected.write_text("owned by another tool\n", encoding="utf-8")
    comp.config.indexing.read_only_memory_dirs = [loop, vault]
    ctx = StubCtx(AppContext.from_components(comp))

    out = await memory_crud.mem_add(content="appended beside a loop", file="x.md", ctx=ctx)

    assert not out.startswith("Error"), out
    assert "appended beside a loop" in (mem_dir / "x.md").read_text(encoding="utf-8")

    refused = await memory_crud.mem_add(
        content="must not land in the vault", file="vault/v.md", ctx=ctx
    )

    assert refused == f"Error: {READ_ONLY_TARGET_DETAIL}"
    assert protected.read_text(encoding="utf-8") == "owned by another tool\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
@pytest.mark.parametrize("field", ["memory_dirs", "read_only_memory_dirs"])
async def test_status_reports_a_looping_root(bm25_only_components, tmp_path, kind, field):
    comp, _mem_dir = bm25_only_components
    loop = tmp_path / "looproot"
    _make_loop(loop, kind)
    indexing = comp.config.indexing
    setattr(indexing, field, [*getattr(indexing, field), loop])
    ctx = StubCtx(AppContext.from_components(comp))

    out = await mem_status(ctx=ctx)

    assert not out.startswith("Error"), out
    assert f"  - {resolve_path(loop)}" in out.splitlines(), out
    if field == "read_only_memory_dirs":
        assert "Read-only roots: 1" in out.splitlines(), out


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
async def test_a_queued_source_that_became_a_loop_stays_queued_and_indexes_once_repaired(
    bm25_only_components, tmp_path, kind
):
    """The debounce drain retries a looping source instead of dropping it as skipped."""
    from memtomem.cli.indexing import _make_indexer
    from memtomem.indexing import debounce

    comp, mem_dir = bm25_only_components
    source = mem_dir / "queued.md"
    _make_loop(source, kind)
    queue_file = tmp_path / "debounce.json"
    debounce.enqueue(str(source), now=100.0, queue_file=queue_file)

    first = await debounce.drain_all(indexer=_make_indexer(comp), queue_file=queue_file)

    assert first.skipped == []
    assert first.dropped == []
    assert [path for path, _message in first.retryable_errors] == [str(source)]
    assert first.remaining == 1

    source.unlink()
    if kind == "chained":
        (source.parent / f"{source.name}-broken").unlink()
    source.write_text("# Queued\n\nindexed after the repair\n", encoding="utf-8")

    second = await debounce.drain_all(indexer=_make_indexer(comp), queue_file=queue_file)

    assert second.errors == []
    assert second.indexed == [str(source)]
    assert second.remaining == 0
    chunks = await comp.storage.list_chunks_by_source(source)
    assert any("indexed after the repair" in c.content for c in chunks)


@pytest.mark.asyncio
async def test_the_drain_also_keeps_a_source_windows_reports_as_unresolvable(
    bm25_only_components, tmp_path, monkeypatch
):
    """Windows fails a link loop with ERROR_CANT_RESOLVE_FILENAME (1921), not ``ELOOP``.

    3.12's ``Path.resolve()`` raised for both, which kept the entry queued. The
    Windows error is injected for one path so every platform runs the case.
    """
    from memtomem.cli.indexing import _make_indexer
    from memtomem.storage import sqlite_helpers
    from memtomem.indexing import debounce

    comp, mem_dir = bm25_only_components
    source = mem_dir / "queued.md"
    queue_file = tmp_path / "debounce.json"
    debounce.enqueue(str(source), now=100.0, queue_file=queue_file)
    real_stat = os.stat

    def _stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(resolve_path(source)):
            exc = OSError(errno.EINVAL, "The name of the file cannot be resolved by the system")
            exc.winerror = 1921
            raise exc
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(sqlite_helpers.os, "stat", _stat)

    result = await debounce.drain_all(indexer=_make_indexer(comp), queue_file=queue_file)

    assert result.skipped == []
    assert [path for path, _message in result.retryable_errors] == [str(source)]
    assert result.remaining == 1


async def _web(components, method: str, url: str) -> dict:
    from httpx import ASGITransport, AsyncClient

    from memtomem.web.app import create_app
    from memtomem.web.deps import require_configured

    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(components, name))
    app.dependency_overrides[require_configured] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.request(method, url)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
async def test_web_reindex_reports_the_loop_and_indexes_the_healthy_root(
    bm25_only_components, tmp_path, kind
):
    comp, mem_dir = bm25_only_components
    note = mem_dir / "a.md"
    note.write_text("# A\n\nreindexed beside a loop\n", encoding="utf-8")
    loop = tmp_path / "looproot"
    _make_loop(loop, kind)
    # The loop first: a raise there would stop the healthy root after it.
    comp.config.indexing.memory_dirs = [loop, mem_dir]

    body = await _web(comp, "POST", "/api/reindex")

    by_path = {entry["path"]: entry for entry in body["results"]}
    assert by_path[str(resolve_path(loop))]["error"] == "not a directory"
    chunks = await comp.storage.list_chunks_by_source(note)
    assert any("reindexed beside a loop" in c.content for c in chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", LOOP_KINDS)
@pytest.mark.parametrize("field", ["memory_dirs", "read_only_memory_dirs"])
async def test_web_memory_dir_status_lists_the_loop_beside_the_healthy_root(
    bm25_only_components, tmp_path, kind, field
):
    comp, mem_dir = bm25_only_components
    loop = tmp_path / "looproot"
    _make_loop(loop, kind)
    indexing = comp.config.indexing
    setattr(indexing, field, [*getattr(indexing, field), loop])

    body = await _web(comp, "GET", "/api/memory-dirs/status")

    paths = {Path(entry["path"]) for entry in body["dirs"]}
    assert mem_dir in paths or mem_dir.resolve() in paths, paths
    assert loop in paths or resolve_path(loop) in paths, paths
