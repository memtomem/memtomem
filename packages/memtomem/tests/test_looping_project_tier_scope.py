"""A looping ``project_memory_dirs`` entry makes project scope refuse, without a path (#3987).

Where project scope is judged against the registered project directories — the
project-context lookup and the registration checks — one entry that is a
symlink loop used to raise Python 3.12's ``RuntimeError("Symlink loop from
'<path>'")``, so ``mem_search``, ``mem_status`` and a project-scoped add failed
for every project with an internal error naming the entry's path. On 3.13+ the
loop resolved instead; a tier that loops outside its ``.memtomem`` directory then
lost its spelling, the cwd's project dropped out of the lookup, and a search with
an explicit ``scope="project_shared"`` read every project's rows.

Which project a broken link belonged to is not inferred: the judgement refuses
with :class:`~memtomem.errors.ProjectDirUnavailable`, on every Python, and
``mem_status`` reports the condition instead of failing. A binding made by
``mem_project_bind`` is not a judgement, so reads of a bound server go on.

Most symlink cases run with the interpreter's own ``resolve`` and with
3.12's exception emulated (``resolution``). For a real loop on disk the
configured spelling's ``stat`` refuses first in both modes; the conversion of
3.12's ``RuntimeError`` itself is pinned by injecting it after a ``stat`` that
succeeds (``test_the_refusal_logs_no_path_from_the_312_error``), and the loop
check of the resolution by a resolution that lands on a loop. The bootstrap
snapshot runs natively on 3.13+ only. The Windows error for a loop (1921) is
injected, so that case runs on every platform.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import StubCtx
from memtomem.config import classify_scope, resolve_project_memory_dirs
from memtomem.errors import PROJECT_DIR_UNAVAILABLE_MESSAGE, ProjectDirUnavailable
from memtomem.runtime.project_context import _resolve_project_context_from_dirs
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.server.tools.pinned import mem_pinned_delete, mem_pinned_list, mem_pinned_set
from memtomem.server.tools.search import mem_search
from memtomem.server.tools.status_config import collect_status_report, mem_status
from memtomem.storage import sqlite_helpers

REFUSAL = f"Error: {PROJECT_DIR_UNAVAILABLE_MESSAGE}"
SECRET = "zebracrossing"

POSIX_SYMLINKS = pytest.mark.skipif(
    sys.platform == "win32", reason="symlink loops and ELOOP are POSIX behaviour"
)
LOOP_KINDS = ("self", "chained-inside", "chained-outside", "dotdot")


@pytest.fixture(params=["native", "emulated-3.12"])
def resolution(request, monkeypatch):
    """``native``: this interpreter's ``resolve``. ``emulated-3.12``: 3.12's exception."""
    if request.param == "emulated-3.12":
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
    return request.param


def _tier(root: Path) -> Path:
    return root / ".memtomem" / "memories"


def _make_loop(tier: Path, kind: str, base: Path) -> Path:
    """Make ``tier``'s registration loop; returns the spelling to register."""
    tier.parent.mkdir(parents=True, exist_ok=True)
    if kind == "self":
        tier.symlink_to(tier, target_is_directory=True)
    elif kind == "chained-inside":
        broken = tier.parent / "broken"
        broken.symlink_to(broken, target_is_directory=True)
        tier.symlink_to(broken, target_is_directory=True)
    elif kind == "chained-outside":
        broken = base / f"elsewhere-{tier.parent.parent.name}"
        broken.symlink_to(broken, target_is_directory=True)
        tier.symlink_to(broken, target_is_directory=True)
    else:
        # The tier is real; its registered spelling passes through a loop that
        # the ``..`` after it erases from a lexical resolution.
        tier.mkdir()
        loop = base / "loop"
        if not loop.is_symlink():
            loop.symlink_to(loop, target_is_directory=True)
        return loop / ".." / tier.relative_to(base)
    return tier


def _snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        key = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[key] = "link->" + str(p.readlink())
        elif p.is_dir():
            out[key] = "dir"
        else:
            out[key] = p.read_text(encoding="utf-8")
    return out


async def _projects(comp, tmp_path: Path, kind: str, where: str) -> SimpleNamespace:
    """Projects A (the cwd), B and C, all registered.

    C and the project whose tier stays healthy each hold one note, indexed while
    every tier is healthy. Then the tier of A (``own``) or B (``other``) is made
    to loop.
    """
    base = tmp_path / "projects"
    a, b, c = base / "A", base / "B", base / "C"
    for root in (a, b, c):
        (root / ".git").mkdir(parents=True)
    looping, healthy = (a, b) if where == "own" else (b, a)
    for root in (c, healthy):
        _tier(root).mkdir(parents=True)
        note = _tier(root) / "secret.md"
        note.write_text(f"## {root.name}\n\n{SECRET} belongs to project {root.name} only\n")
    comp.config.indexing.project_memory_dirs = [_tier(c), _tier(healthy)]
    for root in (c, healthy):
        await comp.index_engine.index_path(_tier(root))
        assert await comp.storage.list_chunks_by_source(_tier(root) / "secret.md")
    registered = _make_loop(_tier(looping), kind, base)
    entries = {looping: registered, healthy: _tier(healthy), c: _tier(c)}
    comp.config.indexing.project_memory_dirs = [entries[a], entries[b], entries[c]]
    return SimpleNamespace(base=base, a=a, b=b, c=c)


# ---------------------------------------------------------------------------
# Every project-scoped call refuses, and says so without a path
# ---------------------------------------------------------------------------


@POSIX_SYMLINKS
@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["own", "other"])
@pytest.mark.parametrize("kind", LOOP_KINDS)
async def test_project_scoped_calls_refuse_without_a_path(
    bm25_only_components, tmp_path, monkeypatch, resolution, kind, where
):
    comp, mem_dir = bm25_only_components
    p = await _projects(comp, tmp_path, kind, where)
    monkeypatch.chdir(p.a)
    ctx = StubCtx(AppContext.from_components(comp))
    before = (_snapshot(p.base), _snapshot(mem_dir))

    answers = {
        "search": await mem_search(query="alpha", ctx=ctx),
        # The 3.13 leak: with A's context lost, this read C's note.
        "search project_shared": await mem_search(query=SECRET, scope="project_shared", ctx=ctx),
        "add": await memory_crud.mem_add(
            content="alpha note", scope="project_shared", confirm_project_shared=True, ctx=ctx
        ),
        "batch add": await memory_crud.mem_batch_add(
            entries=[{"key": "k", "value": "alpha note"}],
            scope="project_shared",
            confirm_project_shared=True,
            ctx=ctx,
        ),
        "pinned": await mem_pinned_list(ctx=ctx),
    }

    assert answers == dict.fromkeys(answers, REFUSAL)
    assert (_snapshot(p.base), _snapshot(mem_dir)) == before


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_mem_status_reports_the_unavailable_context(
    bm25_only_components, tmp_path, monkeypatch, resolution
):
    comp, _ = bm25_only_components
    p = await _projects(comp, tmp_path, "chained-outside", "other")
    monkeypatch.chdir(p.a)
    app = AppContext.from_components(comp)

    data = await collect_status_report(app)
    text = await mem_status(ctx=StubCtx(app))

    assert data["runtime"]["project_context_root"] is None
    assert data["runtime"]["project_context_source"] == "unavailable"
    [warning] = [w for w in data["warnings"] if w["kind"] == "project_dir_unavailable"]
    assert str(tmp_path) not in repr(warning)
    assert not text.startswith("Error"), text
    assert "(unavailable: see warnings)" in text, text


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_mem_status_survives_a_client_cwd_through_the_loop(
    bm25_only_components, tmp_path, resolution
):
    """3.12 raises, naming the path, for a cwd that runs through a loop; status reports on."""
    comp, _ = bm25_only_components
    p = await _projects(comp, tmp_path, "self", "own")
    app = AppContext.from_components(comp)
    app.client_cwd = _tier(p.a) / "sub"

    data = await collect_status_report(app)
    text = await mem_status(ctx=StubCtx(app))

    assert not text.startswith("Error"), text
    assert data["runtime"]["project_context_source"] == "unavailable"
    if resolution == "emulated-3.12" or sys.version_info < (3, 13):
        assert data["runtime"]["cwd"] is None


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_a_bound_server_reads_on_and_refuses_project_writes(
    bm25_only_components, tmp_path, monkeypatch, resolution
):
    """A binding is not a judgement: reads keep it; a write's registration check refuses."""
    comp, mem_dir = bm25_only_components
    p = await _projects(comp, tmp_path, "self", "other")
    monkeypatch.chdir(tmp_path)
    app = AppContext.from_components(comp)
    app.bound_project_root = p.a
    ctx = StubCtx(app)
    before = (_snapshot(p.base), _snapshot(mem_dir))

    search = await mem_search(query=SECRET, scope="project_shared", ctx=ctx)
    add = await memory_crud.mem_add(
        content="alpha note", scope="project_shared", confirm_project_shared=True, ctx=ctx
    )
    batch = await memory_crud.mem_batch_add(
        entries=[{"key": "k", "value": "alpha note"}],
        scope="project_shared",
        confirm_project_shared=True,
        ctx=ctx,
    )
    data = await collect_status_report(app)

    assert "belongs to project A only" in search, search
    assert "belongs to project C only" not in search, search
    assert (add, batch) == (REFUSAL, REFUSAL)
    assert (_snapshot(p.base), _snapshot(mem_dir)) == before
    assert data["runtime"]["project_context_root"] == str(p.a)
    assert data["runtime"]["project_context_source"] == "bound"
    kinds = {w["kind"] for w in data["warnings"]}
    assert "project_dir_unavailable" in kinds
    assert "bound_project_unregistered" not in kinds


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_a_pinned_read_with_a_project_shaped_user_base_reads_on_and_writes_refuse(
    bm25_only_components, tmp_path, monkeypatch, resolution
):
    """``PinnedContextStore`` remembers a ``ConfigError`` from its user-base check and reads on.

    ``require_user_base`` translates the unresolvable registration into
    ``ConfigError`` (#4228), so on a bound server whose ``memory_dirs[0]`` is a
    project-shaped tier, reads stay total while mutations refuse without naming
    the looping registration.
    """
    comp, _ = bm25_only_components
    p = await _projects(comp, tmp_path, "self", "other")
    comp.config.indexing.memory_dirs = [_tier(p.a)]
    app = AppContext.from_components(comp)
    app.bound_project_root = p.a
    ctx = StubCtx(app)

    assert await mem_pinned_list(ctx=ctx) == "[]"
    set_reply = await mem_pinned_set(block_id="note", content="hello", ctx=ctx)
    del_reply = await mem_pinned_delete(block_id="note", ctx=ctx)
    for reply in (set_reply, del_reply):
        assert reply.startswith("Error: "), reply
        assert "indexing.memory_dirs[0]" in reply
        assert "indexing.project_memory_dirs" in reply
        assert str(p.b) not in reply


@POSIX_SYMLINKS
@pytest.mark.asyncio
@pytest.mark.parametrize("queued", ["directory", "file"])
async def test_a_queued_project_source_waits_out_a_loop_and_indexes_after_repair(
    bm25_only_components, tmp_path, resolution, queued
):
    """The debounce drain keeps the entry queued while another tier loops.

    Only the directory case depends on the engine marking the refusal
    retryable: a directory's files fail one by one inside ``index_path``. The
    drain retains the file case without that marking.
    """
    from memtomem.cli.indexing import _make_indexer
    from memtomem.indexing import debounce

    comp, _ = bm25_only_components
    base = tmp_path / "projects"
    healthy = _tier(base / "C")
    healthy.mkdir(parents=True)
    note = healthy / "note.md"
    note.write_text("## C\n\nquokka in a healthy project\n")
    looping = _tier(base / "A")
    comp.config.indexing.project_memory_dirs = [_make_loop(looping, "self", base), healthy]
    queue_file = tmp_path / "debounce.json"
    debounce.enqueue(
        str(healthy if queued == "directory" else note), now=100.0, queue_file=queue_file
    )

    waiting = await debounce.drain_all(indexer=_make_indexer(comp), queue_file=queue_file)

    assert waiting.remaining == 1, waiting
    assert waiting.skipped == [] and waiting.dropped == [], waiting
    assert await comp.storage.list_chunks_by_source(note) == []

    looping.unlink()
    looping.mkdir()
    repaired = await debounce.drain_all(indexer=_make_indexer(comp), queue_file=queue_file)

    assert repaired.remaining == 0, repaired
    assert await comp.storage.list_chunks_by_source(note)


# ---------------------------------------------------------------------------
# The registration checks
# ---------------------------------------------------------------------------


@POSIX_SYMLINKS
@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_classify_scope_refuses_a_project_shaped_path(tmp_path, resolution, kind):
    base = tmp_path / "projects"
    healthy = _tier(base / "C")
    healthy.mkdir(parents=True)
    registered = _make_loop(_tier(base / "A"), kind, base)
    dirs = [registered, healthy]

    with pytest.raises(ProjectDirUnavailable) as raised:
        classify_scope(healthy / "note.md", dirs)
    with pytest.raises(ProjectDirUnavailable):
        resolve_project_memory_dirs(dirs)

    assert str(tmp_path) not in str(raised.value)
    assert raised.value.__suppress_context__ or raised.value.__context__ is None
    # A user-shaped path never reaches the registration check.
    assert classify_scope(tmp_path / "notes" / "a.md", dirs) == ("user", None)


@POSIX_SYMLINKS
@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["bulk", "stream"])
async def test_indexing_a_project_file_records_no_rows_while_a_tier_loops(
    bm25_only_components, tmp_path, resolution, surface
):
    """The file's scope is refused; both surfaces report it as retryable."""
    comp, _ = bm25_only_components
    base = tmp_path / "projects"
    healthy = _tier(base / "C")
    healthy.mkdir(parents=True)
    note = healthy / "note.md"
    note.write_text("## C\n\nquokka in a healthy project\n")
    comp.config.indexing.project_memory_dirs = [
        _make_loop(_tier(base / "A"), "self", base),
        healthy,
    ]

    if surface == "bulk":
        stats = await comp.index_engine.index_path(healthy)
        errors, retryable = list(stats.errors), list(stats.retryable_errors)
    else:
        events = [e async for e in comp.index_engine.index_path_stream(healthy)]
        [done] = [e for e in events if e["type"] == "complete"]
        errors, retryable = list(done["errors"]), list(done["retryable_errors"])

    assert errors == [f"note.md: {PROJECT_DIR_UNAVAILABLE_MESSAGE}"], errors
    assert retryable == errors
    assert await comp.storage.list_chunks_by_source(note) == []


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_langgraph_add_to_a_user_file_answers_target_tier_unknown(
    tmp_path, monkeypatch, resolution
):
    from helpers import isolate_memtomem_env
    from memtomem.integrations.langgraph import MemtomemStore

    isolate_memtomem_env(monkeypatch)
    mem = tmp_path / "mem"
    mem.mkdir()
    base = tmp_path / "projects"
    store = MemtomemStore(
        config_overrides={
            "storage": {"sqlite_path": tmp_path / "lg.db"},
            "indexing": {
                "memory_dirs": [mem],
                "project_memory_dirs": [_make_loop(_tier(base / "B"), "self", base)],
            },
            "embedding": {"dimension": 1024},
            "search": {"enable_dense": False},
        }
    )
    try:
        refused = await store.add("NEW ENTRY", file=str(mem / "notes.md"))
    finally:
        await store.close()

    assert isinstance(refused, dict) and refused.get("error") == "target_tier_unknown", refused
    assert str(tmp_path) not in repr(refused)
    assert not (mem / "notes.md").exists()


# ---------------------------------------------------------------------------
# What still resolves
# ---------------------------------------------------------------------------


@POSIX_SYMLINKS
def test_a_tier_linked_into_another_project_keeps_that_projects_context(tmp_path, resolution):
    a, b = tmp_path / "A", tmp_path / "B"
    _tier(b).mkdir(parents=True)
    _tier(a).parent.mkdir(parents=True)
    _tier(a).symlink_to(_tier(b), target_is_directory=True)

    assert _resolve_project_context_from_dirs([_tier(a)], anchor=b) == b.resolve()
    assert _resolve_project_context_from_dirs([_tier(a)], anchor=a) is None


@POSIX_SYMLINKS
def test_an_acyclic_alias_chain_to_a_healthy_tier_still_resolves(tmp_path, resolution):
    a = tmp_path / "A"
    _tier(a).mkdir(parents=True)
    hop3 = tmp_path / "hop3"
    hop3.symlink_to(_tier(a), target_is_directory=True)
    hop2 = tmp_path / "hop2"
    hop2.symlink_to(hop3, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(hop2, target_is_directory=True)

    assert _resolve_project_context_from_dirs([alias], anchor=a / "sub") == a.resolve()


@POSIX_SYMLINKS
def test_a_resolution_that_lands_on_a_loop_refuses(tmp_path, monkeypatch):
    """The spelling passes ``stat``, but its resolution is a loop (relinked in between)."""
    a = tmp_path / "A"
    _tier(a).mkdir(parents=True)
    loop = tmp_path / "loop"
    loop.symlink_to(loop, target_is_directory=True)
    real_resolve = Path.resolve

    def _resolve(self, *args, **kwargs):
        if self == _tier(a):
            return loop
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve)

    with pytest.raises(ProjectDirUnavailable):
        _resolve_project_context_from_dirs([_tier(a)], anchor=a)


@POSIX_SYMLINKS
def test_a_spelling_that_starts_looping_during_resolution_refuses(tmp_path, monkeypatch):
    """The first probe passes, ``resolve()`` returns a healthy path, the spelling now loops.

    A ``..`` after a link that starts looping in between can erase the loop from
    the result, so the spelling is probed again after resolving.
    """
    a = tmp_path / "A"
    _tier(a).mkdir(parents=True)
    healthy_elsewhere = tmp_path / "elsewhere"
    healthy_elsewhere.mkdir()
    real_stat = os.stat
    real_resolve = Path.resolve
    resolved: list[Path] = []

    def _stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(_tier(a)) and resolved:
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real_stat(path, *args, **kwargs)

    def _resolve(self, *args, **kwargs):
        if self == _tier(a):
            resolved.append(self)
            return healthy_elsewhere
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_helpers.os, "stat", _stat)
    monkeypatch.setattr(Path, "resolve", _resolve)

    with pytest.raises(ProjectDirUnavailable):
        _resolve_project_context_from_dirs([_tier(a)], anchor=a)
    assert resolved == [_tier(a)]


@POSIX_SYMLINKS
def test_a_cwd_that_cannot_be_resolved_does_not_hide_a_loop(tmp_path, monkeypatch, resolution):
    """A deleted cwd gives ``None``; the registrations are judged before that answer."""
    from memtomem.runtime import project_context

    base = tmp_path / "projects"
    registered = _make_loop(_tier(base / "A"), "self", base)

    def _gone():
        raise FileNotFoundError(errno.ENOENT, "No such file or directory")

    monkeypatch.setattr(project_context.os, "getcwd", _gone)

    with pytest.raises(ProjectDirUnavailable):
        _resolve_project_context_from_dirs([registered])


@POSIX_SYMLINKS
@pytest.mark.parametrize("kind", LOOP_KINDS)
def test_an_anchor_through_the_looping_tier_refuses_without_a_path(tmp_path, resolution, kind):
    base = tmp_path / "projects"
    registered = _make_loop(_tier(base / "A"), kind, base)

    with pytest.raises(ProjectDirUnavailable) as raised:
        _resolve_project_context_from_dirs([registered], anchor=registered / "sub")

    assert str(tmp_path) not in str(raised.value)


def test_a_windows_loop_error_refuses_the_lookup(tmp_path, monkeypatch):
    """Windows fails a link loop with ERROR_CANT_RESOLVE_FILENAME (1921), not ``ELOOP``."""
    a, b = tmp_path / "A", tmp_path / "B"
    _tier(a).mkdir(parents=True)
    _tier(b).mkdir(parents=True)
    real_stat = os.stat

    def _stat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(_tier(b)):
            exc = OSError(errno.EINVAL, "The name of the file cannot be resolved by the system")
            exc.winerror = 1921  # type: ignore[attr-defined]
            raise exc
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(sqlite_helpers.os, "stat", _stat)

    with pytest.raises(ProjectDirUnavailable):
        _resolve_project_context_from_dirs([_tier(a), _tier(b)], anchor=a)


@pytest.mark.asyncio
async def test_the_refusal_logs_no_path_from_the_312_error(
    bm25_only_components, tmp_path, monkeypatch, caplog
):
    """3.12's error names the entry; the refusal suppresses it as context.

    ``from None`` keeps ``__context__`` but sets ``__suppress_context__``, so a
    logged traceback does not print the 3.12 error.
    """
    comp, _ = bm25_only_components
    a, b = tmp_path / "A", tmp_path / "B"
    _tier(a).mkdir(parents=True)
    _tier(b).mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [_tier(a), _tier(b)]
    monkeypatch.chdir(a)
    real_resolve = Path.resolve

    def _resolve(self, *args, **kwargs):
        if self == _tier(b):
            raise RuntimeError(f"Symlink loop from {str(self)!r}")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve)
    caplog.set_level(logging.DEBUG)

    out = await mem_search(query="alpha", ctx=StubCtx(AppContext.from_components(comp)))

    assert out == REFUSAL
    assert "Symlink loop from" not in caplog.text
    assert str(tmp_path) not in caplog.text


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_the_watcher_keeps_an_edit_pending_until_the_loop_is_repaired(
    bm25_only_components, tmp_path, resolution
):
    from memtomem.indexing.watcher import FileWatcher

    comp, _ = bm25_only_components
    base = tmp_path / "projects"
    healthy = _tier(base / "C")
    healthy.mkdir(parents=True)
    note = healthy / "note.md"
    note.write_text("## C\n\nquokka in a healthy project\n")
    looping = _tier(base / "A")
    comp.config.indexing.project_memory_dirs = [_make_loop(looping, "self", base), healthy]
    watcher = FileWatcher(
        index_engine=comp.index_engine, config=comp.config.indexing, debounce_ms=100
    )

    assert await watcher._reindex(note) == note
    assert await comp.storage.list_chunks_by_source(note) == []

    looping.unlink()
    looping.mkdir()

    assert await watcher._reindex(note) is None
    assert await comp.storage.list_chunks_by_source(note)


@POSIX_SYMLINKS
@pytest.mark.parametrize(
    "argv", [["search", "q", "--format", "json"], ["pinned", "list", "--json"]]
)
def test_cli_json_commands_answer_the_refusal_in_their_envelope(tmp_path, monkeypatch, argv):
    from contextlib import asynccontextmanager

    from click.testing import CliRunner

    from memtomem.cli import cli

    base = tmp_path / "projects"
    registered = _make_loop(_tier(base / "A"), "self", base)

    @asynccontextmanager
    async def fake_components():
        yield SimpleNamespace(
            config=SimpleNamespace(
                indexing=SimpleNamespace(project_memory_dirs=[registered], memory_dirs=[])
            ),
        )

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, argv)

    assert result.exit_code != 0, result.output
    assert json.loads(result.stdout) == {"error": PROJECT_DIR_UNAVAILABLE_MESSAGE}
    assert str(tmp_path) not in result.output


# ---------------------------------------------------------------------------
# Web
# ---------------------------------------------------------------------------


async def _web(components, method: str, url: str):
    from httpx import ASGITransport, AsyncClient

    from memtomem.web.app import create_app
    from memtomem.web.deps import require_configured

    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(components, name))
    app.dependency_overrides[require_configured] = lambda: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.request(method, url)


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_content_matches_refuses_for_a_stale_key_under_a_looping_tier(
    bm25_only_components, tmp_path, resolution
):
    """A local note indexed while its tier was healthy, then the tier loops."""
    comp, _ = bm25_only_components
    a = tmp_path / "A"
    local = a / ".memtomem" / "memories.local"
    local.mkdir(parents=True)
    note = local / "private.md"
    note.write_text(f"## A\n\n{SECRET} kept local to A\n")
    comp.config.indexing.project_memory_dirs = [local]
    await comp.index_engine.index_path(local)
    assert await comp.storage.list_chunks_by_source(note)
    shutil.rmtree(local)
    _make_loop(local, "chained-outside", tmp_path)
    # The stale key is still indexed when the route runs.
    assert (await comp.storage.get_stats())["total_sources"] == 1

    resp = await _web(comp, "GET", f"/api/sources/content-matches?q={SECRET}")

    assert resp.status_code == 409, resp.text
    assert resp.json() == {"detail": PROJECT_DIR_UNAVAILABLE_MESSAGE}


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_memory_dir_status_lists_the_roots_with_every_source_hidden(
    bm25_only_components, tmp_path, resolution
):
    """A diagnostic listing: totals still read, and nothing counts as listed."""
    comp, mem_dir = bm25_only_components
    (mem_dir / "note.md").write_text("## User\n\nwombat in the user tier\n")
    held = mem_dir / "held.md"
    held.write_text("## Held\n\nnumbat held back from the tree\n")
    await comp.index_engine.index_path(mem_dir)
    assert await comp.storage.hold_source(held, "source_missing")
    base = tmp_path / "projects"
    comp.config.indexing.project_memory_dirs = [_make_loop(_tier(base / "A"), "self", base)]

    status = await _web(comp, "GET", "/api/memory-dirs/status")
    sources = await _web(comp, "GET", "/api/sources")

    assert status.status_code == 200, status.text
    body = status.json()
    assert body["visibility_unavailable"] == PROJECT_DIR_UNAVAILABLE_MESSAGE
    [user] = [d for d in body["dirs"] if d["tier"] == "user"]
    assert user["chunk_count"] > 0
    assert user["hidden_chunk_count"] == user["chunk_count"]
    assert user["hidden_source_file_count"] == user["source_file_count"] == 2
    # The held set does not depend on the registrations, so it is still counted.
    assert user["held_source_file_count"] == 1
    assert 0 < user["held_chunk_count"] < user["chunk_count"]
    assert user["project_local_chunk_count"] == 0
    assert any(d["tier"] == "project" for d in body["dirs"])
    assert sources.status_code == 409, sources.text
    assert sources.json() == {"detail": PROJECT_DIR_UNAVAILABLE_MESSAGE}


@pytest.mark.skipif(
    sys.platform == "win32" or sys.version_info < (3, 13),
    reason="the route's own display of the roots still raises on 3.12 (#3987 section 3)",
)
@pytest.mark.asyncio
async def test_the_bootstrap_snapshot_is_still_served(bm25_only_components, tmp_path):
    comp, _ = bm25_only_components
    base = tmp_path / "projects"
    comp.config.indexing.project_memory_dirs = [_make_loop(_tier(base / "A"), "self", base)]

    resp = await _web(comp, "GET", "/api/bootstrap")

    assert resp.status_code == 200, resp.text
    assert resp.json()["project_context_root"] is None
