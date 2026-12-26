"""ADR-0051 at its edges: whose file it is, which layout applies, and what survives a failure."""

# ruff: noqa: F811 -- fixtures imported from the sibling module

from __future__ import annotations

import dataclasses
import subprocess
from pathlib import Path

import pytest

import memtomem.tools.memory_writer as memory_writer
from memtomem.memory_scope import RETIRED_ENTRY_LINE, is_entry_file, parse_entry_file
from memtomem.tools import entry_replacement as entry_replacement_module
from test_entry_file_changes import RETIRED, _added, _delete, _edit, _long, surfaces
from test_entry_files import (  # noqa: F401  (fixtures)
    MARKER,
    SETUP,
    SURFACES,
    _batch_of,
    _init,
    _memories,
    _today,
    _write_marker,
    every_surface,
    opted_in,
    project,
    repo,
)


UNION = (
    ".memtomem/memories/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]/*-"
    + "[0-9a-f]" * 12
    + ".md merge=union"
)


def _link(link: Path, to: Path) -> None:
    try:
        link.symlink_to(to, target_is_directory=to.is_dir())
    except OSError:
        pytest.skip("cannot create symlinks here")


# ── the line that retires an entry is judged as it will be written ───────


@every_surface
async def test_the_line_is_found_where_the_writer_puts_it(opted_in, surface):
    result = await SURFACES[surface](opted_in, f"  {RETIRED_ENTRY_LINE}\nimportant text")
    assert result.startswith("Error"), result
    assert _memories(opted_in.tier) == []


@every_surface
async def test_a_tag_that_quotes_the_line_is_an_ordinary_tag(opted_in, surface):
    result = await SURFACES[surface](opted_in, "about tags", tags=[RETIRED_ENTRY_LINE])
    assert not result.startswith("Error"), result
    (path,) = _memories(opted_in.tier)
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(path)
    assert RETIRED_ENTRY_LINE in chunk.metadata.tags


# ── only what this call created is removed ───────────────────────────────


@pytest.mark.parametrize("theirs", ["", "\n## Same"])
async def test_a_batch_never_removes_a_file_another_writer_created(opted_in, theirs):
    """It appears between the check and the exclusive create, which then refuses."""
    create = memory_writer._create_judged
    taken: list[Path] = []

    def _raced(path):
        if not taken:
            taken.append(path)
            path.write_text(theirs, encoding="utf-8")
        return create(path)

    opted_in.monkeypatch.setattr(memory_writer, "_create_judged", _raced)
    result = await _batch_of(opted_in, "alpha", "beta")
    assert result.startswith("Error"), result
    assert _memories(opted_in.tier) == taken
    assert taken[0].read_text(encoding="utf-8") == theirs


async def test_a_batch_is_undone_whatever_line_breaks_its_text_has(opted_in):
    index_file = opted_in.comp.index_engine.index_file
    calls = []

    async def _index(path, **kw):
        calls.append(path)
        if len(calls) == 2:
            raise RuntimeError("no index")
        return await index_file(path, **kw)

    opted_in.monkeypatch.setattr(opted_in.comp.index_engine, "index_file", _index)
    result = await _batch_of(opted_in, "one\r\ntwo\r\nthree", "beta")
    assert "nothing was kept" in result, result
    assert _memories(opted_in.tier) == []


async def test_a_batch_the_index_reports_as_failed_is_undone(opted_in):
    """The engine returns an embedding failure; it does not raise it."""
    index_file = opted_in.comp.index_engine.index_file
    calls = []

    async def _index(path, **kw):
        calls.append(path)
        stats = await index_file(path, **kw)
        failed = {"errors": ("embedding failed",), "current_files": 0}
        return dataclasses.replace(stats, **failed) if len(calls) == 2 else stats

    with opted_in.monkeypatch.context() as patch:
        patch.setattr(opted_in.comp.index_engine, "index_file", _index)
        result = await _batch_of(opted_in, "alpha", "beta", "gamma", key="k")
    assert "item 2 of 3" in result and "embedding failed" in result, result
    assert _memories(opted_in.tier) == []
    assert not (await _batch_of(opted_in, "alpha", "beta", "gamma", key="k")).startswith("Error")


@surfaces
async def test_a_failure_before_the_old_file_changes_restores_nothing(opted_in, surface):
    """What somebody saved in the old file meanwhile is not rolled back over."""
    path, chunk = await _added(opted_in)

    def _fail():
        with open(path, "a", encoding="utf-8") as f:
            f.write("\nsaved in an editor\n")
        raise RuntimeError("unexpected")

    opted_in.monkeypatch.setattr(entry_replacement_module, "new_entry_token", _fail)
    ok, answer = await _edit(opted_in, chunk, "edited", surface)
    assert not ok, answer
    assert "saved in an editor" in path.read_text(encoding="utf-8")
    assert _memories(opted_in.tier) == [path]


# ── a batch whose process died ───────────────────────────────────────────


async def _die_during_batch(p, *texts: str, key: str, after: int) -> list[Path]:
    """Leave what a killed process leaves: some files, and a claim nobody finishes."""
    import asyncio

    from memtomem.server.tools import memory_crud

    index_file = p.comp.index_engine.index_file
    calls = []

    async def _index(path, **kw):
        calls.append(path)
        if len(calls) == after:
            raise asyncio.CancelledError
        return await index_file(path, **kw)

    async def _nothing(*_a, **_k):
        return []

    with p.monkeypatch.context() as patch:
        patch.setattr(p.comp.index_engine, "index_file", _index)
        patch.setattr(memory_crud, "_undo_created_entries", _nothing)
        patch.setattr(memory_crud, "_release_idempotency_claim", _nothing)
        with pytest.raises(asyncio.CancelledError):
            await _batch_of(p, *texts, key=key)
    left = _memories(p.tier)
    assert len(left) == after
    return left


async def test_repeating_an_interrupted_batch_finishes_it(opted_in):
    texts = ("alpha", "beta", "gamma")
    left = await _die_during_batch(opted_in, *texts, key="k", after=2)
    result = await _batch_of(opted_in, *texts, key="k")
    assert result.startswith("Batch add complete (3 entries)"), result
    files = _memories(opted_in.tier)
    assert len(files) == 3 and set(left) < set(files)
    stored = sorted(
        [c.content for f in files for c in await opted_in.comp.storage.list_chunks_by_source(f)]
    )
    assert stored == sorted(texts)
    assert "idempotent replay" in await _batch_of(opted_in, *texts, key="k")


async def test_an_entry_changed_since_the_interruption_is_not_written_again(opted_in):
    left = await _die_during_batch(opted_in, "alpha", "beta", key="k", after=2)
    await opted_in.comp.index_engine.index_file(left[0])
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(left[0])
    gone = chunk.content
    assert (await _delete(opted_in, chunk))[0]
    result = await _batch_of(opted_in, "alpha", "beta", key="k")
    assert result.startswith("Batch add complete"), result
    assert _memories(opted_in.tier) == left
    kept = [c.content for f in left for c in await opted_in.comp.storage.list_chunks_by_source(f)]
    assert gone not in kept and len(kept) == 1


async def test_a_file_cut_off_by_the_interruption_is_named_not_accepted(opted_in):
    left = await _die_during_batch(opted_in, "alpha", "beta", key="k", after=1)
    whole = left[0].read_bytes()
    left[0].write_bytes(whole[:-4])
    result = await _batch_of(opted_in, "alpha", "beta", key="k")
    assert result.startswith("Error") and str(left[0]) in result, result
    assert _memories(opted_in.tier) == left and left[0].read_bytes() == whole[:-4]


async def test_a_batch_still_running_elsewhere_is_not_taken_over(opted_in, monkeypatch):
    import asyncio

    from memtomem.context import _atomic

    monkeypatch.setattr(_atomic, "_CRUD_SIDECAR_LOCK_BUDGET_S", 0.3)
    index_file = opted_in.comp.index_engine.index_file
    started, go = asyncio.Event(), asyncio.Event()

    async def _slow(path, **kw):
        started.set()
        await go.wait()
        return await index_file(path, **kw)

    monkeypatch.setattr(opted_in.comp.index_engine, "index_file", _slow)
    first = asyncio.create_task(_batch_of(opted_in, "alpha", "beta", key="k"))
    await started.wait()
    second = await _batch_of(opted_in, "alpha", "beta", key="k")
    go.set()
    assert "in progress" in second
    assert (await first).startswith("Batch add complete")
    assert len(_memories(opted_in.tier)) == 2


# ── what an edit may not lose ────────────────────────────────────────────


@surfaces
async def test_an_edit_keeps_a_quotation_that_looks_like_a_header(opted_in, surface):
    path, chunk = await _added(opted_in)
    quoted = "> replaces: the previous deployment procedure"
    ok, answer = await _edit(opted_in, chunk, f"## New\n\n{quoted}\n\nDetails", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    text = new.read_text(encoding="utf-8")
    assert quoted in text and "Details" in text
    token = parse_entry_file(path).token  # type: ignore[union-attr]
    assert text.count(f"> replaces: {token}\n") == 1


@surfaces
async def test_an_edit_of_the_whole_entry_keeps_who_and_when(opted_in, surface):
    path, chunk = await _added(opted_in, tags=["ops"])
    created = next(r for r in path.read_text().splitlines() if r.startswith("> created:"))
    ok, answer = await _edit(opted_in, chunk, "## Another title\n\nall new", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    text = new.read_text(encoding="utf-8")
    assert created in text
    (row,) = await opted_in.comp.storage.list_chunks_by_source(new)
    assert "author:Jay" in row.metadata.tags
    # The tags were part of the header the edit replaced.
    assert "ops" not in row.metadata.tags


@surfaces
async def test_deleting_the_opening_of_a_long_memory_keeps_who_when_and_title(
    opted_in,
    surface,
):
    path, chunks = await _long(opted_in, surface)
    before = path.read_text(encoding="utf-8").splitlines()
    ok, answer = await _delete(opted_in, chunks[0], surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    text = new.read_text(encoding="utf-8")
    assert "## Long" in text and next(r for r in before if r.startswith("> created:")) in text
    for row in await opted_in.comp.storage.list_chunks_by_source(new):
        assert "author:Jay" in row.metadata.tags


async def test_no_row_of_a_retired_file_survives_a_failed_reindex(opted_in):
    """The rest of the memory is in its new file; the old rows would be a second copy."""
    path, chunks = await _long(opted_in, "web")
    engine = opted_in.comp.index_engine
    index_file = engine.index_file

    async def _index(target, **kw):
        if Path(target) == path:
            raise RuntimeError("no index for the retired file")
        return await index_file(target, **kw)

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    ok, answer = await _delete(opted_in, chunks[1], "web")
    assert ok, answer
    assert path.read_bytes() == RETIRED
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


# ── which layout applies ─────────────────────────────────────────────────


@pytest.mark.parametrize("surface", ["mcp_add", "mcp_batch_add", "cli_add", "web_add"])
async def test_without_a_marker_a_linked_day_file_is_appended_to(project, surface):
    """As before the feature, even when the link leads to a name an entry file could have."""
    real = project.tier / _today() / f"{_today()}-0123456789ab.md"
    real.parent.mkdir()
    real.write_text("## Earlier\n\ntext\n", encoding="utf-8")
    _link(project.tier / f"{_today()}.md", real)
    result = await SURFACES[surface](project, "appended through the link")
    assert not result.startswith("Error"), result
    assert "appended through the link" in real.read_text(encoding="utf-8")


@every_surface
async def test_a_date_directory_that_is_a_link_is_refused(opted_in, surface):
    """Inside the tier it passes containment, but nothing under it reads as an entry file."""
    elsewhere = opted_in.tier / "elsewhere"
    elsewhere.mkdir()
    _link(opted_in.tier / _today(), elsewhere)
    result = await SURFACES[surface](opted_in, "must not land")
    assert result.startswith("Error"), result
    assert list(elsewhere.iterdir()) == []


@every_surface
@pytest.mark.parametrize("change", ["opts in", "opts out"])
async def test_a_layout_that_changes_while_the_write_waits_is_refused(
    project,
    surface,
    change,
):
    marker = project.root / ".memtomem" / "shared-memory.json"
    if change == "opts out":
        _write_marker(project.root)
    engine = project.comp.index_engine
    asked = engine.is_read_only_source

    def _pulled(path):
        # Asked right before the lock is taken: a ``git pull`` lands here.
        if change == "opts in":
            _write_marker(project.root)
        else:
            marker.unlink(missing_ok=True)
        return asked(path)

    project.monkeypatch.setattr(engine, "is_read_only_source", _pulled)
    result = await SURFACES[surface](project, "prepared for the other layout")
    assert result.startswith("Error") and "Retry" in result, result
    assert _memories(project.tier) == []


async def test_opting_in_retires_what_was_indexed_before(project):
    """The file did not change, so without the marker in the receipt it would keep its rows."""
    engine, storage = project.comp.index_engine, project.comp.storage
    path = project.tier / _today() / f"{_today()}-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"## A\n\nold text\n{RETIRED_ENTRY_LINE}\n", encoding="utf-8")
    assert is_entry_file(path)
    for _ in range(2):
        await engine.index_file(path)
    assert await storage.list_chunks_by_source(path)
    _write_marker(project.root)
    await engine.index_file(path)
    assert await storage.list_chunks_by_source(path) == []
    (project.root / ".memtomem" / "shared-memory.json").unlink()
    await engine.index_file(path)
    assert await storage.list_chunks_by_source(path)


async def test_every_other_receipt_is_what_it_was(opted_in, tmp_path):
    """Nothing outside opted-in entry files is indexed again because this feature exists."""
    import memtomem.indexing.engine as engine_module
    from memtomem.indexing import source_receipt

    plain = tmp_path / "plain" / ".memtomem" / "memories"
    entry_name = Path(_today()) / f"{_today()}-0123456789ab.md"
    paths = [
        opted_in.user / "note.md",
        opted_in.user / entry_name,
        plain / f"{_today()}.md",
        plain / entry_name,
        opted_in.tier / f"{_today()}.md",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("## A\n\ntext\n", encoding="utf-8")
    opted_in.comp.config.indexing.project_memory_dirs.append(plain)
    engine = opted_in.comp.index_engine

    # A store written by a version that knows nothing of entry files.
    with opted_in.monkeypatch.context() as patch:
        patch.setattr(engine_module, "keeps_entry_file", lambda *_a: False, raising=False)
        for path in paths:
            await engine.index_file(path)
    chunked = []
    chunk_content = engine.chunk_content
    opted_in.monkeypatch.setattr(
        engine,
        "chunk_content",
        lambda path, *a, **k: chunked.append(path) or chunk_content(path, *a, **k),
    )
    policies = []
    digest = source_receipt.digest

    def _digest(value):
        if isinstance(value, dict) and "chunkers" in value:
            policies.append(value)
        return digest(value)

    opted_in.monkeypatch.setattr(source_receipt, "digest", _digest)
    for path in paths:
        await engine.index_file(path)
    assert chunked == []
    # And the receipt holds the fields it always held, so an older one still matches.
    assert len(policies) == len(paths)
    assert not any("entry_files" in policy for policy in policies)
    entry = opted_in.tier / entry_name
    entry.parent.mkdir()
    entry.write_text("## A\n\ntext\n", encoding="utf-8")
    await engine.index_file(entry)
    assert policies[-1]["entry_files"] is True


@pytest.mark.parametrize("author", ["Jay <jay@example.com>", "jay@example.com"])
async def test_an_address_in_the_author_setting_is_not_written(
    opted_in,
    monkeypatch,
    author,
):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    opted_in.comp.config.memory.author = author
    result = await SURFACES["mcp_add"](opted_in, "who")
    (path,) = _memories(opted_in.tier)
    assert "@" not in path.read_text(encoding="utf-8") and "no author tag" in result


# ── setup asks Git ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("file", "rule", "said"),
    [
        (".gitattributes", ".memtomem/memories/** -merge", "merge=union"),
        (".memtomem/memories/.gitattributes", "*.md merge=binary", "merge=union"),
        (".gitignore", ".memtomem/memories/", "Git ignores shared memory"),
        (".gitignore", ".memtomem/", "Git ignores shared memory"),
        (".gitignore", "!.memtomem/memories/**/.*.lock", "lock files"),
    ],
)
def test_a_rule_that_overrules_the_setup_is_reported(repo, file, rule, said):
    from memtomem.memory_scope import project_uses_entry_files

    # Written after the setup's own lines, so that it wins.
    path = repo / file
    path.parent.mkdir(parents=True, exist_ok=True)
    own = {
        ".gitattributes": f"{UNION}\n",
        ".gitignore": ".memtomem/memories/**/.*.lock\n",
    }.get(file, "")
    path.write_text(f"{own}{rule}\n", encoding="utf-8")
    result = _init(*SETUP)
    assert result.exit_code != 0 and said in result.output, result.output
    assert not project_uses_entry_files(repo)
    path.write_text(own, encoding="utf-8")
    assert _init(*SETUP).exit_code == 0
    assert project_uses_entry_files(repo)


def test_the_note_after_a_clone_counts_no_link(repo, tmp_path):
    _write_marker(repo, MARKER)
    tier = repo / ".memtomem" / "memories"
    tier.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("## Not in the repository\n", encoding="utf-8")
    _link(tier / "linked.md", outside)
    (tier / "real.md").write_text("## A\n\ntext\n", encoding="utf-8")
    result = _init("--confirm-project-shared")
    assert "1 shared memory file from" in result.output, result.output


async def test_picking_a_delete_that_was_already_made_is_an_empty_pick(tmp_path, monkeypatch):
    """The guide says so: plain ``git cherry-pick`` stops and asks, and nothing conflicts."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=J",
                "-c",
                "user.email=j@e.invalid",
                *args,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git("init", "-q", "-b", "main")
    entry = tmp_path / "entry.md"
    entry.write_text("## A\n\ntext\n")
    git("add", "-A")
    git("commit", "-qm", "add")
    git("branch", "other")
    for branch in ("main", "other"):
        git("checkout", "-q", branch)
        entry.write_bytes(RETIRED)
        git("commit", "-qam", f"delete on {branch}")
    picked = git("cherry-pick", "main")
    assert picked.returncode != 0 and "empty" in picked.stdout + picked.stderr
    assert not git("diff", "--name-only", "--diff-filter=U").stdout
    assert git("cherry-pick", "--skip").returncode == 0


# ── stored keys, destinations and markers that move ──────────────────────


async def test_cleaning_up_a_retired_file_never_follows_a_link(opted_in, tmp_path):
    """The path is replaced by a link between the retirement and the cleanup."""
    path, chunks = await _long(opted_in, "web")
    other = opted_in.user / "other.md"
    other.write_text("## Other\n\nunrelated text\n", encoding="utf-8")
    engine, storage = opted_in.comp.index_engine, opted_in.comp.storage
    await engine.index_file(other)
    index_file = engine.index_file

    async def _index(target, **kw):
        if Path(target) != path:
            return await index_file(target, **kw)
        path.unlink()
        _link(path, other)
        raise RuntimeError("no index for the retired file")

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    await _delete(opted_in, chunks[1], "web")
    assert [c.content for c in await storage.list_chunks_by_source(other)] == ["unrelated text"]
    assert await storage.list_chunks_by_source(path, as_stored=True) == []


@pytest.mark.parametrize("marked", [True, False])
async def test_a_linked_day_file_follows_the_layout_of_where_it_lands(project, marked):
    """The adapter lets a user day file lead into a shared tier, with consent."""
    from memtomem.integrations.langgraph import MemtomemStore

    if marked:
        _write_marker(project.root)
    note = project.tier / "notes.md"
    note.write_text("## Earlier\n\ntext\n", encoding="utf-8")
    _link(project.user / f"{_today()}.md", note)
    project.comp.config.indexing.project_memory_dirs = [project.tier]
    nested = project.user / "proj" / ".memtomem" / "memories"
    nested.parent.mkdir(parents=True)
    project.tier.rename(nested)
    if marked:
        _write_marker(project.user / "proj")
    project.comp.config.indexing.project_memory_dirs = [nested]
    (project.user / f"{_today()}.md").unlink()
    _link(project.user / f"{_today()}.md", nested / "notes.md")
    store = MemtomemStore()
    store._components = project.comp
    result = await store.add("through the link", confirm_project_shared=True)
    text = (nested / "notes.md").read_text(encoding="utf-8")
    assert ("error" in result) == marked, result
    assert ("through the link" in text) != marked


@every_surface
async def test_a_marker_that_arrives_stops_a_write_to_a_named_file(project, surface):
    engine = project.comp.index_engine
    asked = engine.is_read_only_source

    def _pulled(path):
        _write_marker(project.root)
        return asked(path)

    project.monkeypatch.setattr(engine, "is_read_only_source", _pulled)
    named = str(project.tier / "team.md") if surface == "langgraph_add" else "team.md"
    result = await SURFACES[surface](project, "to a named file", file=named)
    assert result.startswith("Error") and "Retry" in result, result
    assert _memories(project.tier) == []


async def test_a_retired_file_with_stale_rows_is_not_served(project):
    """Indexed before the marker arrived; the rows stay until the next ``mm index``."""
    from test_excluded_target_writes import _web_client

    engine, storage = project.comp.index_engine, project.comp.storage
    path = project.tier / _today() / f"{_today()}-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"## A\n\nold text\n{RETIRED_ENTRY_LINE}\n", encoding="utf-8")
    await engine.index_file(path)
    (chunk,) = await storage.list_chunks_by_source(path)

    async def _reads() -> list[int]:
        async with _web_client(project.comp) as client:
            whole = await client.get("/api/sources/content", params={"path": str(path)})
            part = await client.get(f"/api/chunks/{chunk.id}/source")
        return [whole.status_code, part.status_code]

    assert await _reads() == [200, 200]
    _write_marker(project.root)
    assert await _reads() == [409, 409]


@pytest.mark.parametrize("raw", ["jay\n@example.com", "jay\u200b@example.com", "j@e\n.com"])
@pytest.mark.parametrize("source", ["setting", "git"])
async def test_an_address_hidden_from_the_first_look_is_not_written(opted_in, raw, source):
    import memtomem.shared_entry as shared_entry

    shared_entry._git_names.clear()
    opted_in.comp.config.memory.author = raw if source == "setting" else ""
    opted_in.monkeypatch.setattr(
        shared_entry, "_git_user_name", lambda _root: raw if source == "git" else ""
    )
    result = await SURFACES["mcp_add"](opted_in, "who")
    (path,) = _memories(opted_in.tier)
    assert "@" not in path.read_text(encoding="utf-8") and "no author tag" in result


@pytest.mark.parametrize("answer", ["no git", "an error", "a timeout"])
def test_setup_does_not_turn_on_what_git_did_not_confirm(repo, monkeypatch, answer):
    from memtomem.cli import mem_cmd
    from memtomem.memory_scope import project_uses_entry_files

    real_run = subprocess.run

    def _run(command, **kw):
        if "check-ignore" not in command:
            return real_run(command, **kw)
        if answer == "a timeout":
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(command, 128, b"", b"fatal: broken")

    if answer == "no git":
        monkeypatch.setattr(mem_cmd.shutil, "which", lambda _name: None)
    else:
        monkeypatch.setattr(mem_cmd.subprocess, "run", _run)
    result = _init(*SETUP)
    assert result.exit_code != 0 and "could not ask Git" in result.output, result.output
    assert not project_uses_entry_files(repo)


@pytest.mark.parametrize(
    ("file", "text", "said"),
    [
        (".gitignore", ".memtomem/\n", "Git ignores shared memory"),
        (
            ".gitattributes",
            f"{UNION}\n.memtomem/memories/** -merge\n",
            "merge=union",
        ),
    ],
)
def test_a_dry_run_reports_a_conflict_it_can_already_see(repo, file, text, said):
    import json

    (repo / file).write_text(text, encoding="utf-8")
    report = json.loads(_init(*SETUP, "--dry-run", "--json").stdout)
    assert report["refusal"]["reason"] == "entry_files_overruled"
    assert said in report["refusal"]["message"]


def test_the_note_after_a_clone_reads_line_breaks_as_the_index_does(repo):
    _write_marker(repo, MARKER)
    day = repo / ".memtomem" / "memories" / "2026-01-02"
    day.mkdir(parents=True)
    (day / "2026-01-02-0123456789ab.md").write_bytes(RETIRED.replace(b"\n", b"\r\n"))
    (day / "2026-01-02-ba9876543210.md").write_bytes(b"## A\r\n\r\ntext\r\n")
    assert "1 shared memory file from" in _init("--confirm-project-shared").output


@pytest.mark.parametrize("secret", ["in the text", "in the author", "nowhere"])
async def test_the_cli_records_one_guard_outcome_per_write(opted_in, secret):
    from memtomem import privacy

    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    if secret == "in the author":
        opted_in.comp.config.memory.author = key
    recorded = []
    record = privacy.record
    opted_in.monkeypatch.setattr(
        privacy, "record", lambda outcome, tool: recorded.append(outcome) or record(outcome, tool)
    )
    await SURFACES["cli_add"](opted_in, key if secret == "in the text" else "plain")
    assert recorded == ["pass" if secret == "nowhere" else "blocked"]
