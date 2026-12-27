"""ADR-0051: one file per write for git-shared project memory.

The first half pins the default: without ``.memtomem/shared-memory.json`` every
surface writes the day file it wrote before. The rest is the opted-in tier.
"""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from helpers import StubCtx, set_home
from memtomem.memory_scope import (
    MemoryScopeError,
    day_file_declaration,
    day_file_name,
    default_write_file_name,
    is_entry_file,
    parse_entry_file,
    project_uses_entry_files,
    shared_memory_marker_path,
    uses_entry_files,
)
from memtomem.server.context import AppContext

MARKER = '{"layout": "entry-files", "version": 1}\n'
TOKEN = "0123456789ab"
BAD_MARKERS = {
    "not json": "{",
    "not utf-8": b"\xff\xfe",
    "not an object": "[]",
    "empty": "",
    "unknown layout": '{"layout": "other", "version": 1}',
    "unknown version": '{"layout": "entry-files", "version": 2}',
    "version is not an integer": '{"layout": "entry-files", "version": true}',
    "no version": '{"layout": "entry-files"}',
    "too large": '{"layout": "entry-files", "version": 1}' + " " * 5000,
    "too deep": "[" * 4000,
}


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _write_marker(root: Path, text: str | bytes = MARKER) -> None:
    path = shared_memory_marker_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())


def _memories(tier: Path) -> list[Path]:
    return sorted(p for p in tier.rglob("*.md"))


@pytest.fixture
async def project(bm25_only_components, tmp_path, monkeypatch):
    """A project with a registered ``project_shared`` tier that has not opted in."""
    comp, mem_dir = bm25_only_components
    set_home(monkeypatch, tmp_path / "home")
    root = (tmp_path / "proj").resolve()
    tier = root / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [tier]
    comp.config.memory.author = "Jay"
    monkeypatch.chdir(root)
    return SimpleNamespace(comp=comp, root=root, tier=tier, user=mem_dir, monkeypatch=monkeypatch)


@pytest.fixture
def opted_in(project):
    _write_marker(project.root)
    return project


# ── one call per surface that can write to project_shared ────────────────


async def _mcp_add(p, text, **kw):
    from memtomem.server.tools.memory_crud import mem_add

    ctx = StubCtx(AppContext.from_components(p.comp))
    return await mem_add(
        content=text, scope="project_shared", confirm_project_shared=True, ctx=ctx, **kw
    )


async def _mcp_batch(p, text, **kw):
    from memtomem.server.tools.memory_crud import mem_batch_add

    entry = {"value": text}
    for src, dst in (("title", "key"), ("tags", "tags")):
        if src in kw:
            entry[dst] = kw.pop(src)
    ctx = StubCtx(AppContext.from_components(p.comp))
    return await mem_batch_add(
        entries=[entry], scope="project_shared", confirm_project_shared=True, ctx=ctx, **kw
    )


async def _cli(p, text, *, file=None, title=None, tags=(), namespace=None):
    import click

    from memtomem.cli.memory import _add

    @contextlib.asynccontextmanager
    async def _components(**_kw):
        yield p.comp

    p.monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _components)
    try:
        await _add(
            text,
            title,
            list(tags),
            file,
            scope="project_shared",
            confirm_project_shared=True,
            namespace=namespace,
        )
    except click.ClickException as exc:
        return f"Error: {exc.message}"
    return "ok"


async def _web(p, text, **kw):
    from test_excluded_target_writes import _web_client

    body = {"content": text, "scope": "project_shared", "confirm_project_shared": True, **kw}
    async with _web_client(p.comp) as client:
        resp = await client.post("/api/add", json=body)
    return resp.text if resp.status_code == 200 else f"Error: {resp.json()['detail']}"


async def _langgraph(p, text, **kw):
    """The adapter reaches the tier only when it is the user base."""
    from memtomem.integrations.langgraph import MemtomemStore

    p.comp.config.indexing.memory_dirs = [p.tier, p.user]
    store = MemtomemStore()
    store._components = p.comp
    result = await store.add(text, confirm_project_shared=True, **kw)
    if "error" in result:
        return f"Error: {result.get('detail', result['error'])}"
    return json.dumps(result)


SURFACES = {
    "mcp_add": _mcp_add,
    "mcp_batch_add": _mcp_batch,
    "cli_add": _cli,
    "web_add": _web,
    "langgraph_add": _langgraph,
}
every_surface = pytest.mark.parametrize("surface", list(SURFACES))


# ── without the marker nothing changes ───────────────────────────────────


@every_surface
async def test_without_the_marker_two_writes_share_the_day_file(project, surface):
    for text in ("first memory", "second memory"):
        result = await SURFACES[surface](project, text, title="T", tags=["ops"])
        assert not result.startswith("Error"), result
        assert "author" not in result

    day = project.tier / f"{_today()}.md"
    assert _memories(project.tier) == [day]
    created = r"> created: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
    entry = '\n## T\n\n{created}\n> tags: ["ops"]\n\n{body}\n'
    assert re.fullmatch(
        "".join(
            re.escape(entry)
            .replace(re.escape("{created}"), created)
            .replace(re.escape("{body}"), body)
            for body in ("first memory", "second memory")
        ),
        day.read_text(encoding="utf-8"),
    )
    assert sorted(p.name for p in project.tier.rglob("*") if p.is_file()) == [
        f".{day.name}.lock",
        day.name,
    ]


@every_surface
async def test_without_the_marker_git_is_not_asked_and_a_named_file_is_written(project, surface):
    import memtomem.shared_entry as shared_entry

    def _asked(root):
        raise AssertionError("asked git for an author without a marker")

    project.monkeypatch.setattr(shared_entry, "_git_user_name", _asked)
    project.comp.config.memory.author = ""
    named = str(project.tier / "team.md") if surface == "langgraph_add" else "team.md"
    result = await SURFACES[surface](project, "a named file", file=named)
    assert not result.startswith("Error"), result
    assert [p.name for p in _memories(project.tier)] == ["team.md"]


# ── the opted-in tier ────────────────────────────────────────────────────


@every_surface
async def test_each_write_creates_its_own_file_and_names_its_author(opted_in, surface):
    for text in ("first memory", "second memory"):
        result = await SURFACES[surface](opted_in, text, namespace="shared:proj", tags=["ops"])
        assert not result.startswith("Error"), result

    files = _memories(opted_in.tier)
    assert len(files) == 2
    for path in files:
        assert path.parent == opted_in.tier / _today()
        assert is_entry_file(path)
        assert day_file_declaration(path) == ("shared:proj", True)
        (chunk,) = await opted_in.comp.storage.list_chunks_by_source(path)
        assert chunk.metadata.namespace == "shared:proj"
        assert chunk.metadata.scope == "project_shared"
        assert set(chunk.metadata.tags) == {"ops", "author:Jay"}
    texts = "".join(p.read_text(encoding="utf-8") for p in files)
    assert "first memory" in texts and "second memory" in texts


@every_surface
async def test_a_named_file_is_refused(opted_in, surface):
    named = str(opted_in.tier / "team.md") if surface == "langgraph_add" else "team.md"
    result = await SURFACES[surface](opted_in, "a named file", file=named)
    assert result.startswith("Error") and "one file per shared memory" in result, result
    assert [p for p in opted_in.tier.rglob("*")] == []


@every_surface
@pytest.mark.parametrize("bad", list(BAD_MARKERS))
async def test_an_unusable_marker_refuses_the_write(project, surface, bad):
    _write_marker(project.root, BAD_MARKERS[bad])
    result = await SURFACES[surface](project, "must not land")
    assert result.startswith("Error") and "shared-memory.json" in result, result
    assert [p for p in project.tier.rglob("*")] == []


async def test_the_user_and_local_tiers_ignore_a_marker(opted_in):
    from memtomem.server.tools.memory_crud import mem_add

    local = opted_in.root / ".memtomem" / "memories.local"
    local.mkdir()
    opted_in.comp.config.indexing.project_memory_dirs.append(local)
    ctx = StubCtx(AppContext.from_components(opted_in.comp))
    for scope, base in (("user", opted_in.user), ("project_local", local)):
        for _ in range(2):
            await mem_add(content=f"note for {scope}", scope=scope, ctx=ctx)
        assert _memories(base) == [base / f"{_today()}.md"]
        assert "author" not in (base / f"{_today()}.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add", "cli_add"])
async def test_a_namespace_change_under_the_lock_converges_on_one_file(opted_in, surface):
    """The token is the operation's: drawn per attempt, no two names would agree."""
    from memtomem.server.tools import memory_crud

    answers = iter(["aaa", "bbb", "bbb", "bbb"])
    if surface == "cli_add":
        opted_in.monkeypatch.setattr(
            "memtomem.cli._session_state.resolve_session_write_namespace",
            AsyncMock(side_effect=lambda storage: next(answers)),
        )
    else:

        async def _capture(app, namespace):
            return None, next(answers)

        opted_in.monkeypatch.setattr(memory_crud, "capture_session_and_namespace", _capture)

    result = await SURFACES[surface](opted_in, "moved with its session")

    assert not result.startswith("Error"), result
    (path,) = _memories(opted_in.tier)
    assert day_file_declaration(path) == ("bbb", True)


@every_surface
async def test_a_file_already_at_the_name_is_not_appended_to(opted_in, surface):
    import memtomem.shared_entry as shared_entry

    taken = opted_in.tier / _today() / f"{_today()}-{TOKEN}.md"
    taken.parent.mkdir()
    taken.write_text("someone else's\n", encoding="utf-8")
    opted_in.monkeypatch.setattr(shared_entry, "new_entry_token", lambda: TOKEN)
    result = await SURFACES[surface](opted_in, "must not be appended")
    assert result.startswith("Error") and "already exists" in result, result
    assert taken.read_text(encoding="utf-8") == "someone else's\n"


async def _batch_of(p, *texts: str, key: str | None = None) -> str:
    from memtomem.server.tools.memory_crud import mem_batch_add

    ctx = StubCtx(AppContext.from_components(p.comp))
    return await mem_batch_add(
        entries=[{"key": "Same", "value": t} for t in texts],
        scope="project_shared",
        confirm_project_shared=True,
        idempotency_key=key,
        ctx=ctx,
    )


async def _texts(p) -> list[str]:
    """Every indexed memory of the tier."""
    files = _memories(p.tier)
    return sorted([c.content for f in files for c in await p.comp.storage.list_chunks_by_source(f)])


async def test_a_batch_is_one_file_per_entry_under_one_key(opted_in):
    result = await _batch_of(opted_in, "alpha", "", "beta", key="k")
    assert result.startswith("Batch add complete (3 entries)") and "Skipped: 1" in result
    files = _memories(opted_in.tier)
    assert len(files) == 2
    for path in files:
        assert str(path) in result
        text = path.read_text(encoding="utf-8")
        assert text.count("> created:") == text.count("author:Jay") == 1
    again = await _batch_of(opted_in, "alpha", "", "beta", key="k")
    assert "idempotent replay" in again and all(str(path) in again for path in files)
    assert _memories(opted_in.tier) == files


@pytest.mark.parametrize(
    "fails",
    [
        "append",
        "partly written",
        "wholly written",
        "index",
        "index quietly",
        "emptied",
        "cancelled",
    ],
)
async def test_a_batch_saves_each_item_on_its_own(opted_in, fails):
    """A failure undoes nothing, stops no other item, and is never told as saved."""
    import asyncio
    import dataclasses

    import memtomem.tools.memory_writer as memory_writer

    engine = opted_in.comp.index_engine
    append, index_file = memory_writer.append_entry, engine.index_file
    calls = {"append": 0, "index": 0}

    def _append(path, content, **kw):
        calls["append"] += 1
        if calls["append"] == 2 and fails == "partly written":
            path.write_text("## Sa", encoding="utf-8")
        if calls["append"] == 2 and fails == "wholly written":
            append(path, content, **kw)
        if calls["append"] == 2 and fails in ("append", "partly written", "wholly written"):
            raise OSError("disk full")
        return append(path, content, **kw)

    async def _index(path, **kw):
        calls["index"] += 1
        if calls["index"] == 2 and fails == "index":
            raise RuntimeError("no index")
        if calls["index"] == 2 and fails == "cancelled":
            raise asyncio.CancelledError
        if calls["index"] == 2 and fails == "emptied":
            path.write_text("", encoding="utf-8")
        stats = await index_file(path, **kw)
        if calls["index"] == 2 and fails == "index quietly":
            return dataclasses.replace(stats, errors=("embedding failed",), current_files=0)
        return stats

    batch = ("a", "b", "c")
    with opted_in.monkeypatch.context() as patch:
        patch.setattr(memory_writer, "append_entry", _append)
        patch.setattr(engine, "index_file", _index)
        if fails == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await _batch_of(opted_in, *batch, key="k")
            result = ""
        else:
            result = await _batch_of(opted_in, *batch, key="k")
    left = _memories(opted_in.tier)
    if fails == "cancelled":
        assert len(left) == 2
    else:
        assert result.startswith("Error: 1 of 3 items") and "2 were" in result, result
        said_saved = [r for r in result.splitlines() if r.startswith("- Saved:")]
        assert [r.split()[2] for r in said_saved] == ["[0]", "[2]"]
        (failed,) = [f for f in left if not any(str(f) in r for r in said_saved)] or [None]
        assert (failed is None) == (fails == "append")
        if failed is not None:
            assert str(failed) in result
        assert ("Not confirmed: [1]" in result) == (fails != "append")

    again = await _batch_of(opted_in, *batch, key="k")
    files = _memories(opted_in.tier)
    assert len(files) == 3 and set(files) >= set(left)
    if fails == "append":
        assert again.startswith("Batch add complete"), again
        assert await _texts(opted_in) == list(batch)
    else:
        # It may be on disk, and this call does not know, so it writes nothing again.
        assert again.startswith("Error: 1 of 3 items") and "Not confirmed: [1]" in again, again


async def test_batches_under_one_key_do_not_interfere(opted_in):
    """Each item has its own key: the caller's, its place and what it says."""
    await _batch_of(opted_in, "a", "b", key="k")
    for texts in (("x", "b"), ("b", "a"), ("a", "b", "c"), ("a", "a")):
        result = await _batch_of(opted_in, *texts, key="k")
        assert result.startswith("Batch add complete"), result
    # Only an equal item at an equal place is a repeat.
    assert await _texts(opted_in) == ["a", "a", "b", "b", "c", "x"]
    # And only under the same key.
    assert (await _batch_of(opted_in, "a", key="other")).startswith("Batch add complete")
    assert await _texts(opted_in) == ["a", "a", "a", "b", "b", "c", "x"]


async def test_two_running_batches_under_one_key_write_no_item_twice(opted_in):
    import asyncio

    engine = opted_in.comp.index_engine
    index_file = engine.index_file
    started, go = asyncio.Event(), asyncio.Event()

    async def _slow(path, **kw):
        started.set()
        await go.wait()
        return await index_file(path, **kw)

    opted_in.monkeypatch.setattr(engine, "index_file", _slow)
    first = asyncio.create_task(_batch_of(opted_in, "a", "b", key="k"))
    await started.wait()
    second = asyncio.create_task(_batch_of(opted_in, "a", "x", key="k"))
    await asyncio.sleep(0.05)
    go.set()
    assert (await first).startswith("Batch add complete")
    answer = await second
    assert "Not confirmed: [0]" in answer and "Saved: [1]" in answer, answer
    assert await _texts(opted_in) == ["a", "b", "x"]


async def test_a_batch_item_is_gated_when_it_is_written(opted_in):
    """Excluded or read-only since the batch began: the item is refused, not written."""
    engine = opted_in.comp.index_engine
    index_file = engine.index_file

    async def _index(path, **kw):
        stats = await index_file(path, **kw)
        opted_in.monkeypatch.setattr(engine, "is_excluded", lambda _path: True)
        return stats

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    result = await _batch_of(opted_in, "a", "b", "c")
    assert "Saved: [0]" in result and "Not saved: [1, 2]" in result, result
    assert len(_memories(opted_in.tier)) == 1


async def test_a_batch_follows_a_namespace_change_between_items(opted_in):
    from memtomem.server.tools import memory_crud

    ctx = StubCtx(AppContext.from_components(opted_in.comp))
    app = ctx.request_context.lifespan_context
    engine = opted_in.comp.index_engine
    index_file = engine.index_file

    async def _index(path, **kw):
        stats = await index_file(path, **kw)
        app.current_namespace = "bbb"
        return stats

    app.current_namespace = "aaa"
    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    result = await memory_crud.mem_batch_add(
        entries=[{"value": "one"}, {"value": "two"}],
        scope="project_shared",
        confirm_project_shared=True,
        ctx=ctx,
    )
    assert "- Namespace: aaa" in result and "- Namespace: bbb" in result, result
    assert {day_file_declaration(f) for f in _memories(opted_in.tier)} == {
        ("aaa", True),
        ("bbb", True),
    }


async def test_a_batch_records_one_guard_outcome_per_item_and_one_consent(opted_in):
    from memtomem import privacy

    consents = []
    opted_in.monkeypatch.setattr(
        privacy, "emit_project_shared_confirmation", lambda **kw: consents.append(kw["surface"])
    )
    before = privacy.snapshot()["by_tool"].get("mem_batch_add", {}).get("pass", 0)
    alone = privacy.snapshot()["by_tool"].get("mem_add", {}).get("pass", 0)
    await _batch_of(opted_in, "a", "b")
    after = privacy.snapshot()["by_tool"]
    assert after["mem_batch_add"]["pass"] == before + 2
    assert after.get("mem_add", {}).get("pass", 0) == alone
    assert consents == ["mem_batch_add"]


@every_surface
async def test_an_entry_that_would_be_born_retired_is_refused(opted_in, surface):
    from memtomem.memory_scope import RETIRED_ENTRY_LINE

    result = await SURFACES[surface](opted_in, f"quoting\n{RETIRED_ENTRY_LINE}\nhere")
    assert result.startswith("Error") and RETIRED_ENTRY_LINE in result, result
    assert _memories(opted_in.tier) == []
    result = await SURFACES[surface](opted_in, f"quoting `{RETIRED_ENTRY_LINE}` inline")
    assert not result.startswith("Error"), result


async def test_a_replayed_key_creates_no_second_file(opted_in):
    first = await _mcp_add(opted_in, "once", idempotency_key="k")
    second = await _mcp_add(opted_in, "once", idempotency_key="k")
    assert second.startswith(first.split("\n\n")[0])
    assert len(_memories(opted_in.tier)) == 1


# ── names and markers ────────────────────────────────────────────────────


@pytest.mark.parametrize("namespace", [None, "default", "shared:proj", "프로젝트", "a" * 200])
def test_an_entry_file_declares_what_its_day_file_declares(tmp_path, namespace):
    tier = tmp_path / ".memtomem" / "memories"
    day = day_file_name(namespace, "default", date_str="2026-01-02")
    name = default_write_file_name(namespace, "default", date_str="2026-01-02", token=TOKEN)
    assert name == f"2026-01-02/{day.removesuffix('.md')}-{TOKEN}.md"
    assert day_file_declaration(tier / name) == day_file_declaration(tier / day)
    parsed = parse_entry_file(tier / name)
    assert parsed is not None and parsed.token == TOKEN
    again = parsed.successor(date_str="2026-03-04", token="ba9876543210")
    assert parse_entry_file(tier / again) == (
        "2026-03-04",
        parsed.namespace_part,
        "ba9876543210",
    )
    assert default_write_file_name(namespace, "default", date_str="2026-01-02", token=None) == day
    assert not is_entry_file(tier / day)


@pytest.mark.parametrize(
    "name",
    [
        f"shared-copies/2026-01-02-{TOKEN}.md",
        f"2026-01-03/2026-01-02-{TOKEN}.md",
        f"consolidated/2026-01-02-notes-run3-{TOKEN}.md",
        "2026-01-02/2026-01-02.md",
        "2026-01-02.md",
    ],
)
def test_other_names_are_not_entry_files(tmp_path, name):
    tier = tmp_path / ".memtomem" / "memories"
    assert not is_entry_file(tier / name)


def test_the_users_own_memories_directory_never_opts_in(tmp_path):
    """``~/.memtomem/memories`` is spelled like a project tier of ``$HOME``."""
    _write_marker(tmp_path)
    tier = tmp_path / ".memtomem" / "memories"
    assert not uses_entry_files(tier, "user")
    assert uses_entry_files(tier, "project_shared")


def test_a_linked_marker_is_refused(tmp_path):
    real = tmp_path / "elsewhere.json"
    real.write_text(MARKER, encoding="utf-8")
    marker = shared_memory_marker_path(tmp_path)
    marker.parent.mkdir()
    try:
        marker.symlink_to(real)
    except OSError:
        pytest.skip("cannot create symlinks here")
    with pytest.raises(MemoryScopeError, match="not a regular file"):
        project_uses_entry_files(tmp_path)


# ── the author ───────────────────────────────────────────────────────────


def _git_repo(root: Path, *, name: str | None) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for key, value in (("user.name", name), ("user.email", "jay@example.com")):
        if value is not None:
            subprocess.run(["git", "-C", str(root), "config", key, value], check=True)


async def _author_tags(p) -> list[str]:
    (path,) = _memories(p.tier)
    (chunk,) = await p.comp.storage.list_chunks_by_source(path)
    assert "jay@example.com" not in path.read_text(encoding="utf-8")
    return [t for t in chunk.metadata.tags if t.startswith("author:")]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Git Kim", ["author:Git Kim"]),
        ("김 지은", ["author:김 지은"]),
        ("Kim, Jay\u202e\x07", ["author:Kim Jay"]),
        ("x" * 200, ["author:" + "x" * 64]),
        ("jay@example.com", []),
        ("Jay <jay@example.com>", []),
    ],
)
async def test_the_author_comes_from_the_projects_git_name(opted_in, monkeypatch, name, expected):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opted_in.comp.config.memory.author = ""
    _git_repo(opted_in.root, name=name)
    result = await _mcp_add(opted_in, "who wrote this")
    assert await _author_tags(opted_in) == expected
    assert ("no author tag" in result) == (not expected)


@every_surface
async def test_without_any_name_the_write_lands_and_says_so(opted_in, monkeypatch, capsys, surface):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opted_in.comp.config.memory.author = "\n\x00 "
    result = await SURFACES[surface](opted_in, "anonymous")
    assert await _author_tags(opted_in) == []
    captured = capsys.readouterr()
    assert "no author tag" in result + captured.out + captured.err


async def test_git_is_asked_once_for_many_writes(opted_in, monkeypatch):
    import memtomem.shared_entry as shared_entry

    asked = []
    names = iter(["", "Jay", "Kim"])
    monkeypatch.setattr(
        shared_entry, "_git_user_name", lambda root: asked.append(root) or next(names)
    )
    opted_in.comp.config.memory.author = ""
    assert "no author tag" in await _mcp_add(opted_in, "before the name was set")
    for n in range(3):
        assert "no author tag" not in await _mcp_add(opted_in, f"write {n}")
    assert len(asked) == 2
    monkeypatch.setattr(shared_entry, "_GIT_NAME_TTL_S", 0.0)
    shared_entry._git_names.clear()
    await _mcp_add(opted_in, "a minute later")
    assert len(asked) == 3
    assert "author:Kim" in "".join(p.read_text(encoding="utf-8") for p in _memories(opted_in.tier))


@every_surface
async def test_the_callers_own_author_tag_is_kept_alone(opted_in, surface):
    await SURFACES[surface](opted_in, "quoted", tags=["author:Someone Else"])
    assert await _author_tags(opted_in) == ["author:Someone Else"]


@every_surface
async def test_the_guard_reads_the_author(opted_in, surface):
    opted_in.comp.config.memory.author = "AKIA" + "ABCDEFGHIJKLMNOP"
    result = await SURFACES[surface](opted_in, "harmless body")
    assert result.startswith("Error"), result
    assert _memories(opted_in.tier) == []


# ── mm mem init --entry-files ────────────────────────────────────────────


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("COLUMNS", "400")
    set_home(monkeypatch, tmp_path / "home")
    (tmp_path / "home").mkdir()
    root = (tmp_path / "repo").resolve()
    _git_repo(root, name="Jay")
    monkeypatch.chdir(root)
    return root


def _init(*args: str):
    from click.testing import CliRunner

    from memtomem.cli import cli

    return CliRunner().invoke(cli, ["mem", "init", "--scope", "project_shared", *args])


SETUP = ("--entry-files", "--confirm-project-shared")
SETUP_FILES = (".gitignore", ".gitattributes", ".memtomem/shared-memory.json")


def test_init_writes_the_setup_once_and_keeps_what_was_there(repo):
    (repo / ".gitignore").write_bytes(b"*.pyc\r\nno newline at the end")
    result = _init(*SETUP)
    assert result.exit_code == 0, result.output
    assert json.loads((repo / SETUP_FILES[2]).read_text()) == {
        "layout": "entry-files",
        "version": 1,
    }
    assert project_uses_entry_files(repo)
    ignore = (repo / ".gitignore").read_bytes()
    assert ignore.startswith(b"*.pyc\r\nno newline at the end\n")
    before = [(repo / name).read_bytes() for name in SETUP_FILES]
    again = _init(*SETUP)
    assert again.exit_code == 0 and "already set up" in again.output
    assert [(repo / name).read_bytes() for name in SETUP_FILES] == before


def test_the_rules_do_what_they_are_for(repo):
    assert _init(*SETUP).exit_code == 0
    day = ".memtomem/memories/2026-01-02"

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
        ).stdout

    ignored = git("check-ignore", f"{day}/.x.md.lock", f"{day}.md", ".memtomem/memories/.d.md.lock")
    assert ignored.split() == [f"{day}/.x.md.lock", ".memtomem/memories/.d.md.lock"]
    entry = f"{day}/2026-01-02-{TOKEN}.md"
    assert "merge: union" in git("check-attr", "merge", "--", entry)
    # A day file holds many entries, which the union would mix without a conflict.
    assert "merge: unspecified" in git("check-attr", "merge", "--", f"{day}.md")
    assert "merge: unspecified" in git("check-attr", "merge", "--", "README.md")


def test_a_dry_run_reports_and_writes_nothing(repo):
    def snapshot():
        return sorted(p.relative_to(repo) for p in repo.rglob("*") if ".git/" not in f"{p}/")

    before = snapshot()
    result = _init(*SETUP, "--dry-run", "--json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["entry_files"] == dict.fromkeys(
        ["shared-memory.json", ".gitignore", ".gitattributes"], False
    )
    assert report["ready"] is False
    assert snapshot() == before

    assert _init(*SETUP).exit_code == 0
    report = json.loads(_init(*SETUP, "--dry-run", "--json").stdout)
    assert set(report["entry_files"].values()) == {True} and report["ready"] is True
    plain = json.loads(_init("--confirm-project-shared", "--dry-run", "--json").stdout)
    assert "entry_files" not in plain


def test_init_refuses_a_marker_it_cannot_read_and_registers_nothing(repo):
    _write_marker(repo, '{"layout": "entry-files", "version": 9}')
    result = _init(*SETUP)
    assert result.exit_code != 0 and "does not support" in result.output
    assert not any((repo / name).exists() for name in SETUP_FILES[:2])
    config = repo.parent / "home" / ".memtomem" / "config.json"
    assert not config.exists() or "repo" not in config.read_text()
    report = json.loads(_init(*SETUP, "--dry-run", "--json").stdout)
    assert report["refusal"]["reason"] == "entry_files_blocked"


def test_entry_files_belong_to_the_shared_tier_of_a_git_repository(repo, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from memtomem.cli import cli

    result = CliRunner().invoke(cli, ["mem", "init", "--entry-files"])
    assert result.exit_code == 2 and "project_shared" in result.output
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").touch()
    monkeypatch.chdir(plain)
    assert "not a git repository" in _init(*SETUP).output
    assert not (plain / ".memtomem").exists()


def test_a_teammate_registers_the_clone_and_is_told_how_to_index_it(repo, tmp_path):
    """The committed marker alone changes nothing on a machine that has not run init.

    Each ``mm`` is a process of its own: the CLI reads its configuration's path at import.
    """
    import os
    import shlex
    import sys

    def mm(home: str, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "HOME": str(tmp_path / home),
            "USERPROFILE": str(tmp_path / home),
            "MEMTOMEM_EMBEDDING__PROVIDER": "none",
            "PYTHONIOENCODING": "utf-8",
        }
        return subprocess.run(
            [sys.executable, "-c", "from memtomem.cli import cli; cli()", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    shared = ("--scope", "project_shared", "--confirm-project-shared")
    setup = mm("home", repo, "mem", "init", *shared, "--entry-files")
    assert setup.returncode == 0, setup.stderr
    added = mm("home", repo, "add", "we deploy on tuesdays", *shared, "-n", "shared:proj")
    assert added.returncode == 0, added.stderr
    for args in (["add", "-A"], ["commit", "-qm", "memory"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)

    (tmp_path / "home2").mkdir()
    clone = (tmp_path / "cl one").resolve()
    subprocess.run(["git", "clone", "-q", str(repo), str(clone)], check=True)
    assert mm("home2", clone, "add", "not yet", *shared).returncode != 0
    assert len(_memories(clone / ".memtomem" / "memories")) == 1

    result = mm("home2", clone, "mem", "init", *shared)
    assert result.returncode == 0, result.stderr
    assert "1 shared memory file from this repository still needs indexing" in result.stdout
    (command,) = re.findall(r"^    (mm index .*)$", result.stdout, re.MULTILINE)
    assert mm("home2", clone, *shlex.split(command)[1:]).returncode == 0
    found = mm("home2", clone, "recall", "--tag-filter", "author:Jay", "--format", "json")
    assert "we deploy on tuesdays" in found.stdout
    again = mm("home2", clone, "mem", "init", *shared).stdout
    assert (
        "Nothing to do" in again and "If the setup came with a pull" in again and command in again
    )


async def test_a_linked_worktree_follows_the_registered_checkouts_marker(
    opted_in, tmp_path, monkeypatch
):
    """Its writes land in the main checkout (ADR-0050), so that checkout's marker decides."""
    _git_repo(opted_in.root, name="Jay")

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(opted_in.root), *args], check=True, capture_output=True)

    git("commit", "-q", "--allow-empty", "-m", "start")
    worktree = tmp_path / "elsewhere"
    git("worktree", "add", "-q", str(worktree))
    assert not shared_memory_marker_path(worktree).exists()
    monkeypatch.chdir(worktree)
    result = await _mcp_add(opted_in, "from the worktree")
    assert not result.startswith("Error"), result
    (path,) = _memories(opted_in.tier)
    assert is_entry_file(path)
    assert not (worktree / ".memtomem").exists()


def test_the_author_setting_is_unset_by_default_and_reads_the_environment():
    from memtomem.config import Mem2MemConfig

    assert Mem2MemConfig.from_environment({}).memory.author == ""
    config = Mem2MemConfig.from_environment({"MEMTOMEM_MEMORY__AUTHOR": "Jay"})
    assert config.memory.author == "Jay"
