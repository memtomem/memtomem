"""ADR-0051 §2: an entry file is changed so that no failure loses text and git still merges."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from helpers import StubCtx
from memtomem.server.component_factory import close_components, create_components
from memtomem.config import Mem2MemConfig
from memtomem.memory_scope import day_file_declaration, is_entry_file, parse_entry_file
from memtomem.server.context import AppContext
from memtomem.tools import entry_replacement as entry_replacement_module
from memtomem.tools.entry_replacement import with_replaced_token
from memtomem.tools.memory_writer import SourceRemovedError
from test_entry_files import MARKER, _mcp_add, _memories, _today, _write_marker
from test_entry_files import opted_in, project  # noqa: F401  (fixtures)
from test_excluded_target_writes import _web_client

BODY = "\n".join(
    f"Line {n} of a memory long enough for git to call two copies similar." for n in range(12)
)
EDITED = BODY.replace("Line 3 ", "Line three, corrected, ")


async def _edit(p, chunk, text: str, surface: str = "mcp") -> tuple[bool, str]:
    if surface == "web":
        async with _web_client(p.comp) as client:
            resp = await client.patch(
                f"/api/chunks/{chunk.id}",
                json={"new_content": text, "confirm_project_shared": True},
            )
        return resp.status_code == 200, resp.text
    from memtomem.server.tools.memory_crud import mem_edit

    ctx = StubCtx(AppContext.from_components(p.comp))
    result = await mem_edit(
        chunk_id=str(chunk.id), new_content=text, confirm_project_shared=True, ctx=ctx
    )
    return not result.startswith("Error"), result


async def _delete(p, chunk, surface: str = "mcp") -> tuple[bool, str]:
    if surface == "web":
        async with _web_client(p.comp) as client:
            resp = await client.delete(f"/api/chunks/{chunk.id}?confirm_project_shared=true")
        return resp.status_code == 200, resp.text
    from memtomem.server.tools.memory_crud import mem_delete

    ctx = StubCtx(AppContext.from_components(p.comp))
    result = await mem_delete(chunk_id=str(chunk.id), confirm_project_shared=True, ctx=ctx)
    return not result.startswith("Error"), result


async def _added(p, text: str = BODY, **kw):
    """One saved entry: its file and its chunk."""
    before = set(_memories(p.tier))
    result = await _mcp_add(p, text, title="Deploys", **kw)
    assert not result.startswith("Error"), result
    (path,) = set(_memories(p.tier)) - before
    (chunk,) = await p.comp.storage.list_chunks_by_source(path)
    return path, chunk


surfaces = pytest.mark.parametrize("surface", ["mcp", "web"])


@surfaces
async def test_an_edit_goes_to_a_new_file_and_leaves_the_old_one_empty(opted_in, surface):  # noqa: F811
    old, chunk = await _added(opted_in, tags=["ops"], namespace="shared:proj")
    before = old.read_text(encoding="utf-8")

    ok, answer = await _edit(opted_in, chunk, EDITED, surface)

    assert ok, answer
    assert old.read_bytes() == b""
    (new,) = set(_memories(opted_in.tier)) - {old}
    assert is_entry_file(new) and day_file_declaration(new) == ("shared:proj", True)
    token = parse_entry_file(old).token  # type: ignore[union-attr]
    created = next(line for line in before.splitlines() if line.startswith("> created:"))
    assert new.read_text(encoding="utf-8") == before.replace(BODY, EDITED).replace(
        created, f"{created}\n> replaces: {token}"
    )
    storage = opted_in.comp.storage
    assert await storage.list_chunks_by_source(old) == []
    (row,) = await storage.list_chunks_by_source(new)
    assert row.content == EDITED
    assert row.metadata.namespace == "shared:proj"
    assert set(row.metadata.tags) == {"ops", "author:Jay"}
    if surface == "web":
        assert str(row.id) in answer and "Line three" in answer
    else:
        assert str(new) in answer


@surfaces
async def test_the_edited_entry_can_be_edited_again(opted_in, surface):  # noqa: F811
    first, chunk = await _added(opted_in)
    assert (await _edit(opted_in, chunk, "second text", surface))[0]
    (second,) = set(_memories(opted_in.tier)) - {first}
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(second)
    ok, answer = await _edit(opted_in, chunk, "third text", surface)
    assert ok, answer
    (third,) = set(_memories(opted_in.tier)) - {first, second}
    text = third.read_text(encoding="utf-8")
    assert text.count("> replaces:") == 1
    assert f"> replaces: {parse_entry_file(second).token}" in text  # type: ignore[union-attr]
    assert first.read_bytes() == second.read_bytes() == b""


async def test_editing_one_entry_of_a_batch_keeps_the_others(opted_in):  # noqa: F811
    from memtomem.server.tools.memory_crud import mem_batch_add

    ctx = StubCtx(AppContext.from_components(opted_in.comp))
    await mem_batch_add(
        entries=[{"key": k, "value": f"{k} {BODY}"} for k in ("One", "Two", "Three")],
        scope="project_shared",
        confirm_project_shared=True,
        ctx=ctx,
    )
    (old,) = _memories(opted_in.tier)
    two = next(
        c for c in await opted_in.comp.storage.list_chunks_by_source(old) if "Two" in c.content
    )
    ok, answer = await _edit(opted_in, two, "Two, corrected", "web")
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {old}
    rows = await opted_in.comp.storage.list_chunks_by_source(new)
    assert [c.content.split()[0] for c in sorted(rows, key=lambda c: c.metadata.start_line)] == [
        "One",
        "Two,",
        "Three",
    ]
    assert "Two, corrected" in answer


@surfaces
async def test_deleting_the_only_entry_keeps_an_empty_file(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    ok, answer = await _delete(opted_in, chunk, surface)
    assert ok, answer
    assert path.read_bytes() == b""
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


@surfaces
async def test_without_the_marker_changes_stay_in_place(project, surface):  # noqa: F811
    path, chunk = await _added(project)
    text = path.read_text(encoding="utf-8")
    ok, answer = await _edit(project, chunk, EDITED, surface)
    assert ok, answer
    assert _memories(project.tier) == [path]
    assert path.read_text(encoding="utf-8") == text.replace(BODY, EDITED)
    (chunk,) = await project.comp.storage.list_chunks_by_source(path)
    ok, answer = await _delete(project, chunk, surface)
    assert ok, answer
    # The blank line before the entry's heading stays, as it does today.
    assert path.read_text(encoding="utf-8") == "\n"


@surfaces
async def test_a_day_file_from_before_the_opt_in_is_edited_in_place(project, surface):  # noqa: F811
    path, chunk = await _added(project)
    _write_marker(project.root)
    ok, answer = await _edit(project, chunk, EDITED, surface)
    assert ok, answer
    assert _memories(project.tier) == [path] and "Line three" in path.read_text(encoding="utf-8")


@surfaces
async def test_an_unusable_marker_refuses_both_changes(opted_in, surface):  # noqa: F811
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    _write_marker(opted_in.root, "{")
    for ok, answer in (
        await _edit(opted_in, chunk, EDITED, surface),
        await _delete(opted_in, chunk, surface),
    ):
        assert not ok and "shared-memory.json" in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before


# ── failures ─────────────────────────────────────────────────────────────


@surfaces
@pytest.mark.parametrize(
    "fails", ["create", "index_new", "index_new_quietly", "empty", "index_old"]
)
async def test_no_failure_loses_text(opted_in, surface, fails):  # noqa: F811
    old, chunk = await _added(opted_in)
    before = old.read_bytes()
    engine = opted_in.comp.index_engine
    index_file = engine.index_file
    indexed: list[Path] = []

    async def _index(path, **kw):
        indexed.append(Path(path))
        new = Path(path) != old
        if fails == "index_new" and new:
            raise RuntimeError("no index for the new file")
        if fails == "index_old" and not new and indexed.count(old) == 1:
            raise RuntimeError("no index for the old file")
        stats = await index_file(path, **kw)
        if fails == "index_new_quietly" and new:
            import dataclasses

            return dataclasses.replace(stats, errors=("embedding failed",))
        return stats

    opted_in.monkeypatch.setattr(engine, "index_file", _index)

    def _refuse(*_a, **_k):
        if fails == "empty":
            raise SourceRemovedError("the old file is gone")
        raise OSError("disk full")

    if fails == "create":
        opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _refuse)
    elif fails == "empty":
        opted_in.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _refuse)

    ok, answer = await _edit(opted_in, chunk, EDITED, surface)

    assert not ok, answer
    assert old.read_bytes() == before
    new = set(_memories(opted_in.tier)) - {old}
    if fails == "create":
        assert new == set() and "keeps the earlier text" in answer
        return
    (path,) = new
    assert EDITED in path.read_text(encoding="utf-8")
    for said in (str(path), str(old), "Do not repeat the edit"):
        assert said in answer, answer


async def test_an_old_file_changed_meanwhile_is_not_emptied(opted_in):  # noqa: F811
    """The new file holds the text that was read; what somebody added since is only in the old one."""
    old, chunk = await _added(opted_in)
    create = entry_replacement_module.append_blocks

    def _create_then_append(*args, **kw):
        result = create(*args, **kw)
        with open(old, "a", encoding="utf-8") as f:
            f.write("\nadded by an editor\n")
        return result

    opted_in.monkeypatch.setattr(entry_replacement_module, "append_blocks", _create_then_append)
    ok, answer = await _edit(opted_in, chunk, EDITED)
    assert not ok and "Do not repeat the edit" in answer
    assert "added by an editor" in old.read_text(encoding="utf-8")


@surfaces
async def test_an_edit_the_guard_refuses_writes_no_file(opted_in, surface):  # noqa: F811
    """A secret split across the edit and the text it joins is only visible in the whole file."""
    old, chunk = await _added(opted_in)
    before = old.read_bytes()
    from memtomem import privacy

    hit = privacy.scan("AKIA" + "ABCDEFGHIJKLMNOP")
    real = privacy.scan
    opted_in.monkeypatch.setattr(
        privacy, "scan", lambda text, **kw: hit if "> replaces:" in text else real(text, **kw)
    )
    ok, answer = await _edit(opted_in, chunk, EDITED, surface)
    assert not ok, answer
    assert _memories(opted_in.tier) == [old] and old.read_bytes() == before


# ── the header line ──────────────────────────────────────────────────────

T = "0123456789ab"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            '\n## A\n\n> created: x\n> tags: ["a"]\n\nbody\n\n## B\n\n> created: y\n\nmore\n',
            f'\n## A\n\n> created: x\n> replaces: {T}\n> tags: ["a"]\n\nbody\n\n## B\n\n> created: y\n\nmore\n',
        ),
        (
            "## A\n\n> created: x\n> replaces: ffffffffffff\n\nbody\n",
            f"## A\n\n> created: x\n> replaces: {T}\n\nbody\n",
        ),
        ("## A\nbody\n", f"## A\n> replaces: {T}\n\nbody\n"),
        ("## A\n", f"## A\n\n> replaces: {T}\n"),
        ("body\n", f"> replaces: {T}\n\nbody\n"),
        (
            "---\ntags: [x]\n---\n\n## A\n\n> created: x\n\nbody\n",
            f"---\ntags: [x]\n---\n\n## A\n\n> created: x\n> replaces: {T}\n\nbody\n",
        ),
        (
            "## A\n\nbody\n\n> replaces: a quotation\n",
            f"## A\n\n> replaces: {T}\n\nbody\n\n> replaces: a quotation\n",
        ),
    ],
)
def test_the_replaced_token_goes_into_the_first_header(text, expected):
    assert with_replaced_token(text, T) == expected


# ── two clones ───────────────────────────────────────────────────────────


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    assert not check or result.returncode == 0, f"git {args}: {result.stdout}{result.stderr}"
    return result


@pytest.fixture
async def clones(tmp_path, monkeypatch):
    """``make(marker)``: a repository with one shared memory, cloned to two machines."""
    from helpers import isolate_memtomem_env, set_home

    isolate_memtomem_env(monkeypatch)
    set_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opened = []

    async def machine(name: str, origin: Path):
        root = (tmp_path / name).resolve()
        _git(tmp_path, "clone", "-q", str(origin), str(root))
        _git(root, "config", "user.name", name)
        _git(root, "config", "user.email", f"{name}@example.com")
        tier = root / ".memtomem" / "memories"
        config = Mem2MemConfig()
        config.storage.sqlite_path = tmp_path / f"{name}.db"
        config.indexing.memory_dirs = [tmp_path / f"{name}-user"]
        config.indexing.project_memory_dirs = [tier]
        config.embedding.dimension = 1024
        config.search.enable_dense = False
        comp = await create_components(config, load_ambient_config=False)
        opened.append(comp)
        (tmp_path / f"{name}-user").mkdir()
        return SimpleNamespace(comp=comp, root=root, tier=tier, monkeypatch=monkeypatch)

    async def make(marker: bool = True):
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        author = await machine("author", origin)
        author.tier.mkdir(parents=True)
        (author.root / ".gitignore").write_text(".memtomem/memories/**/.*.lock\n")
        if marker:
            _write_marker(author.root, MARKER)
        monkeypatch.chdir(author.root)
        await _added(author)
        _git(author.root, "add", "-A")
        _git(author.root, "commit", "-qm", "start")
        _git(author.root, "push", "-q", "origin", "HEAD:main")
        pair = [await machine(name, origin) for name in ("ann", "bob")]
        for p in pair:
            await p.comp.index_engine.index_path(p.tier)
        return pair

    yield make
    for comp in opened:
        await close_components(comp)


async def _act(p, action: str) -> None:
    p.monkeypatch.chdir(p.root)
    if action == "add":
        result = await _mcp_add(p, f"A new memory from {p.root.name}")
        assert not result.startswith("Error"), result
    else:
        rows = [
            c
            for f in _memories(p.tier)
            for c in await p.comp.storage.list_chunks_by_source(f)
            if "Line 0" in c.content
        ]
        (chunk,) = rows
        edited = BODY.replace("Line 3 ", f"Line three, as {p.root.name} says, ")
        ok, answer = await _edit(p, chunk, edited) if action == "edit" else await _delete(p, chunk)
        assert ok, answer
    _git(p.root, "add", "-A")
    _git(p.root, "commit", "-qm", f"{action} by {p.root.name}")


def _combine(ann: Path, bob: Path, how: str) -> bool:
    """Bring bob's commit into ann's branch; whether it went in without a conflict."""
    _git(ann, "fetch", "-q", str(bob), "+main:bob")
    if how == "rebase":
        _git(ann, "checkout", "-q", "bob")
        done = _git(ann, "rebase", "main", check=False)
    else:
        args = {
            "merge": ["merge", "--no-edit", "bob"],
            "squash": ["merge", "--squash", "bob"],
            "cherry-pick": ["cherry-pick", "--allow-empty", "--keep-redundant-commits", "bob"],
        }[how]
        done = _git(ann, *args, check=False)
        if how == "squash" and done.returncode == 0:
            _git(ann, "commit", "-qm", "squash", "--allow-empty")
    return done.returncode == 0 and not _git(ann, "status", "--porcelain").stdout


HOW = ["merge", "rebase", "squash", "cherry-pick"]


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(
    ("ann_does", "bob_does", "kept"),
    [
        ("add", "add", ["Line 3 ", "from ann", "from bob"]),
        ("edit", "edit", ["as ann says", "as bob says"]),
        ("edit", "delete", ["as ann says"]),
        ("delete", "edit", ["as bob says"]),
        ("delete", "delete", []),
    ],
)
async def test_two_clones_merge_without_a_conflict(clones, how, ann_does, bob_does, kept):
    ann, bob = await clones()
    await _act(ann, ann_does)
    await _act(bob, bob_does)

    assert _combine(ann.root, bob.root, how)

    text = "".join(f.read_text(encoding="utf-8") for f in _memories(ann.tier))
    said = ["Line 3 ", "from ann", "from bob", "as ann says", "as bob says"]
    assert [phrase for phrase in said if phrase in text] == kept
    assert "<<<<" not in text
    if (ann_does, bob_does) == ("edit", "edit"):
        (first,) = [f for f in _memories(ann.tier) if f.read_bytes() == b""]
        assert text.count(f"> replaces: {parse_entry_file(first).token}") == 2  # type: ignore[union-attr]

    # And the merged tree indexes to exactly those memories.
    await ann.comp.index_engine.index_path(ann.tier)
    rows = [
        c.content
        for f in _memories(ann.tier)
        for c in await ann.comp.storage.list_chunks_by_source(f)
    ]
    assert len(rows) == len(kept)


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize(
    ("ann_does", "bob_does"), [("add", "add"), ("edit", "edit"), ("edit", "delete")]
)
async def test_the_day_file_conflicts_where_entry_files_do_not(clones, how, ann_does, bob_does):
    """The control: the same steps without the marker, so the test above can fail."""
    ann, bob = await clones(marker=False)
    await _act(ann, ann_does)
    await _act(bob, bob_does)
    assert not _combine(ann.root, bob.root, how)


async def test_the_union_rule_merges_the_day_files_of_older_versions(clones):
    """The rule ``mm mem init --entry-files`` writes, for a writer that ignores the marker."""
    ann, bob = await clones(marker=False)
    for p in (ann, bob):
        (p.root / ".gitattributes").write_text(".memtomem/memories/** merge=union\n")
        await _act(p, "add")
    assert _combine(ann.root, bob.root, "merge")
    (day,) = _memories(ann.tier)
    text = day.read_text(encoding="utf-8")
    assert "from ann" in text and "from bob" in text and "<<<<" not in text


async def test_the_documented_limit_a_delete_after_a_squash_merge_comes_back(clones):
    """docs/guides/team-shared-memory.md states it; this says when it stops being true."""
    ann, bob = await clones()
    await _act(bob, "add")
    assert _combine(ann.root, bob.root, "squash")
    (path,) = [f for f in _memories(bob.tier) if "from bob" in f.read_text(encoding="utf-8")]
    (chunk,) = await bob.comp.storage.list_chunks_by_source(path)
    ok, answer = await _delete(bob, chunk)
    assert ok, answer
    _git(bob.root, "commit", "-qam", "delete")
    assert _combine(ann.root, bob.root, "merge")
    assert "from bob" in "".join(f.read_text(encoding="utf-8") for f in _memories(ann.tier))


async def test_a_cold_rebuild_restores_the_namespace(opted_in, tmp_path):  # noqa: F811
    """From the files alone: a teammate's index, or this one after its database is lost."""
    await _added(opted_in, namespace="shared:proj")
    (old, chunk) = await _added(opted_in, "to be edited", namespace="agent-runtime:planner")
    assert (await _edit(opted_in, chunk, "edited"))[0]

    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "rebuilt.db"
    config.indexing.memory_dirs = [opted_in.user]
    config.indexing.project_memory_dirs = [opted_in.tier]
    config.embedding.dimension = 1024
    config.search.enable_dense = False
    comp = await create_components(config, load_ambient_config=False)
    try:
        await comp.index_engine.index_path(opted_in.tier)
        found = {
            c.metadata.namespace: c.content
            for f in _memories(opted_in.tier)
            for c in await comp.storage.list_chunks_by_source(f)
        }
    finally:
        await close_components(comp)
    assert found == {"shared:proj": BODY, "agent-runtime:planner": "edited"}
    assert old.parent.name == _today()
