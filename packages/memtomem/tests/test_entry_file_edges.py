"""ADR-0051 at its edges: whose file it is, which layout applies, and what survives a failure."""

# ruff: noqa: F811 -- fixtures imported from the sibling module

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import memtomem.tools.memory_writer as memory_writer
from memtomem.cli.mem_cmd import _ENTRY_FILES_RULES
from memtomem.memory_scope import RETIRED_ENTRY_LINE, is_entry_file, keeps_entry_file
from memtomem.tools import entry_replacement as entry_replacement_module
from test_entry_file_changes import RETIRED, _added, _delete, _edit, surfaces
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
    project_uses_entry_files,
    repo,
)


UNION = "\n".join(_ENTRY_FILES_RULES[1][2])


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


# ── another writer's file is left alone ───────────────────────────────


@pytest.mark.parametrize("theirs", ["", "\n## Same"])
async def test_a_batch_leaves_a_file_another_writer_created(opted_in, theirs):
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
    assert result.startswith("Error: 1 of 2") and "Saved: [1]" in result, result
    assert taken[0] in _memories(opted_in.tier) and len(_memories(opted_in.tier)) == 2
    assert taken[0].read_text(encoding="utf-8") == theirs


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


# ── what an edit may not lose ────────────────────────────────────────────


@surfaces
async def test_an_edit_keeps_a_quotation_that_looks_like_a_header(opted_in, surface):
    path, chunk = await _added(opted_in)
    quoted = "> replaces: 0123456789ab"
    ok, answer = await _edit(opted_in, chunk, f"## New\n\n{quoted}\n\nDetails", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    text = new.read_text(encoding="utf-8")
    assert quoted in text and "Details" in text
    assert text.count("> replaces:") == 1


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


async def test_no_other_receipt_has_the_entry_files_field(opted_in, tmp_path):
    """The marker is part of the receipt of an opted-in entry file only.

    That is all it shows. A receipt also names the code that wrote it, so a new
    version indexes every file again once, as every new version does.
    """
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

    # Receipts without the field, from this same code.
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

    # Written after the setup's own lines, so that it wins.
    path = repo / file
    path.parent.mkdir(parents=True, exist_ok=True)
    own = {
        ".gitattributes": f"{UNION}\n",
        ".gitignore": ".memtomem/memories/**/.*.lock\n",
    }.get(file, "")
    path.write_text(f"{own}{rule}\n", encoding="utf-8")
    before = sorted(p for p in repo.rglob("*") if ".git" not in p.parts)
    result = _init(*SETUP)
    assert result.exit_code != 0 and said in result.output, result.output
    if file == ".memtomem/memories/.gitattributes":
        # Git can answer this one only once the setup's own rule is there to be overruled.
        assert "the setup is not complete" in result.output
    else:
        assert "nothing was written" in result.output
        assert sorted(p for p in repo.rglob("*") if ".git" not in p.parts) == before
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


async def _added_long(p, text: str):
    before = set(_memories(p.tier))
    result = await SURFACES["mcp_add"](p, text, title="Entry")
    assert not result.startswith("Error"), result
    (path,) = set(_memories(p.tier)) - before
    return path, result


# ── a file that is retired, and an entry that holds nothing to find ──────


async def _stale_row(p):
    """A row of a file that is retired since the marker came with a pull."""
    from memtomem.memory_scope import shared_memory_marker_path

    shared_memory_marker_path(p.root).unlink(missing_ok=True)
    path = p.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    body = "> created: 2026-01-02T03:04:05+00:00\n\nthe same text\n"
    path.write_text(f"\n## Gone\n\n{body}\n## Other\n\n{RETIRED_ENTRY_LINE}\n", encoding="utf-8")
    await p.comp.index_engine.index_file(path)
    rows = await p.comp.storage.list_chunks_by_source(path)
    _write_marker(p.root)
    return path, next(row for row in rows if "the same text" in row.content)


@surfaces
async def test_a_retired_file_is_not_changed_through_a_stale_row(project, surface):
    """The row does not show the line, and an edit would bring the memory back."""
    path, chunk = await _stale_row(project)
    before = path.read_bytes()
    for ok, answer in (
        await _edit(project, chunk, "back again", surface),
        await _delete(project, chunk, surface),
    ):
        assert not ok and "replaced or deleted already" in answer, answer
    assert _memories(project.tier) == [path] and path.read_bytes() == before


async def _dedup(p, keep, drop) -> str:
    from helpers import StubCtx
    from memtomem.server.context import AppContext
    from memtomem.server.tools.dedup_decay import mem_dedup_remove

    return await mem_dedup_remove(
        keep_id=str(keep.id),
        remove_id=str(drop.id),
        confirm_project_shared=True,
        ctx=StubCtx(AppContext.from_components(p.comp)),
    )


@pytest.mark.parametrize("member", ["removed", "kept", "in a day file", "marker breaks"])
async def test_dedup_takes_no_shared_memory_of_an_opted_in_repository(project, member):
    """Each of two people could remove the other's keeper, and Git would merge that."""
    text = "\n## Same\n\n> created: 2026-01-02T03:04:05+00:00\n\nthe same text\n"
    entry = project.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    if member == "in a day file":
        entry = project.tier / "2026-01-02.md"
    other = project.user / "other.md"
    rows = []
    for path in (entry, other):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        await project.comp.index_engine.index_file(path)
        rows += await project.comp.storage.list_chunks_by_source(path)
    shared, own = rows
    _write_marker(project.root, "{" if member == "marker breaks" else MARKER)
    answer = await _dedup(project, *((shared, own) if member == "kept" else (own, shared)))
    said = "shared-memory.json" if member == "marker breaks" else "one file per memory"
    assert answer.startswith("Error") and said in answer, answer
    assert entry.read_text(encoding="utf-8") == other.read_text(encoding="utf-8") == text


@every_surface
async def test_an_entry_with_nothing_to_find_is_refused(opted_in, surface):
    result = await SURFACES[surface](opted_in, "## Deploy on Tuesday")
    assert result.startswith("Error") and "only a heading" in result, result
    assert _memories(opted_in.tier) == []


async def test_without_a_marker_a_heading_alone_is_saved_as_before(project):
    assert not (await SURFACES["mcp_add"](project, "## Deploy on Tuesday")).startswith("Error")


@surfaces
async def test_an_edit_down_to_a_heading_is_refused(opted_in, surface):
    path, chunk = await _added(opted_in)
    before = path.read_bytes()
    ok, answer = await _edit(opted_in, chunk, "## Deploy on Tuesday", surface)
    assert not ok and "only a heading" in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before


@surfaces
async def test_nothing_is_rolled_back_over_another_writer(opted_in, surface):
    """What an editor adds to the retired file while its index pass fails is theirs."""
    path, chunk = await _added(opted_in)
    index_file = opted_in.comp.index_engine.index_file

    async def _index(target, **kw):
        if Path(target) != path:
            return await index_file(target, **kw)
        with open(path, "ab") as f:
            f.write(b"added by an editor\n")
        raise RuntimeError("no index")

    opted_in.monkeypatch.setattr(opted_in.comp.index_engine, "index_file", _index)
    ok, answer = await _edit(opted_in, chunk, "edited", surface)
    assert not ok and "Do not repeat the edit" in answer, answer
    assert path.read_bytes() == RETIRED + b"added by an editor\n"
    (new,) = set(_memories(opted_in.tier)) - {path}
    assert "edited" in new.read_text(encoding="utf-8")


async def test_the_new_file_is_locked_until_the_old_one_is_retired(opted_in):
    from memtomem.context._atomic import async_writable_memory_file_lock

    path, chunk = await _added(opted_in)
    check = entry_replacement_module.EntryReplacement._require_retired
    tried = []

    async def _require_retired(self, *args):
        with pytest.raises(TimeoutError):
            async with async_writable_memory_file_lock(self.created, timeout=0.05):
                pass
        tried.append(self.created)
        await check(self, *args)

    opted_in.monkeypatch.setattr(
        entry_replacement_module.EntryReplacement, "_require_retired", _require_retired
    )
    assert (await _edit(opted_in, chunk, "edited"))[0]
    assert tried and path.read_bytes() == RETIRED


async def test_a_batch_key_used_elsewhere_does_not_answer_for_the_items(opted_in):
    from helpers import StubCtx
    from memtomem.server.context import AppContext
    from memtomem.server.tools.memory_crud import _batch_item_key, mem_batch_add

    app = AppContext.from_components(opted_in.comp)
    ctx = StubCtx(app)
    # The second is the key an item of the shared batch below has.
    for key in ("k", _batch_item_key(opted_in.root, "k", None, 0, ("Same", "ours", None))):
        first = await mem_batch_add(entries=[{"value": "mine"}], idempotency_key=key, ctx=ctx)
        assert first.startswith("Batch add complete")
    assert "only a heading" in await _batch_of(opted_in, "## Only this", key="k")
    result = await _batch_of(opted_in, "ours", key="k")
    assert "idempotent replay" not in result and len(_memories(opted_in.tier)) == 1, result
    again = await mem_batch_add(entries=[{"value": "mine"}], idempotency_key="k", ctx=ctx)
    assert "idempotent replay" in again


def test_setup_asks_about_the_day_files_that_are_there(repo):
    """A rule for one year says nothing about the names to come."""
    tier = repo / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    (tier / "2026-05-04.md").write_text("## A\n\ntext\n")
    (repo / ".gitattributes").write_text(".memtomem/memories/2026-*.md merge=union\n")
    result = _init(*SETUP)
    assert result.exit_code != 0 and "2026-05-04.md" in result.output, result.output
    assert not project_uses_entry_files(repo)


@pytest.mark.parametrize("name", ["*--*.md", "*-????????????????.md", "20*.md"])
def test_setup_finds_a_union_over_any_shape_of_day_file(repo, name):
    (repo / ".gitattributes").write_text(f".memtomem/memories/{name} merge=union\n")
    result = _init(*SETUP)
    assert result.exit_code != 0 and "without a conflict" in result.output, result.output
    assert not project_uses_entry_files(repo)


def test_a_fresh_dry_run_reports_a_union_over_day_files(repo):
    (repo / ".gitattributes").write_text("*.md merge=union\n")
    report = json.loads(_init(*SETUP, "--dry-run", "--json").stdout)
    assert report["refusal"]["reason"] == "entry_files_overruled", report
    before = sorted(p.name for p in repo.iterdir())
    assert _init(*SETUP).exit_code != 0
    assert sorted(p.name for p in repo.iterdir() if p.name != ".memtomem") == before
    assert (repo / ".gitattributes").read_text() == "*.md merge=union\n"


@pytest.mark.parametrize(
    ("name", "is_one"),
    [
        ("2026-01-02/2026-01-02-0123456789ab.md", True),
        ("2026-01-02/2026-01-02--team-a-0123456789abcdef-0123456789ab.md", True),
        ("2026-01-02/2026-01-02--0123456789abcdef-0123456789ab.md", True),
        ("2026-01-02/2026-01-02--notes-0123456789ab.md", False),
        ("2026-01-02/2026-01-02--x0123456789abcdef-0123456789ab.md", False),
        ("2026-01-02/notes-0123456789ab.md", False),
        ("2026-01-03/2026-01-02-0123456789ab.md", False),
        ("notes/2026-01-02/2026-01-02-0123456789ab.md", False),
        ("2026-01-02-0123456789ab.md", False),
    ],
)
def test_one_answer_to_what_an_entry_file_is(repo, name, is_one):
    """The index, the merge rule and setup's report agree on name and depth."""
    assert _init(*SETUP).exit_code == 0
    path = repo / ".memtomem/memories" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"## A\n\ntext\n\n{RETIRED_ENTRY_LINE}\n", encoding="utf-8")
    assert is_entry_file(path) == is_one
    if "2026-01-03" not in name:  # A glob cannot compare the two dates.
        rule = subprocess.run(
            ["git", "-C", str(repo), "check-attr", "merge", "--", str(path)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert rule.strip().endswith("union") == is_one, rule
    report = json.loads(_init("--confirm-project-shared", "--dry-run", "--json").stdout)
    assert report["replaced_with_text"] == ([name] if is_one else [])
    assert keeps_entry_file(path, "project_shared") == is_one


async def test_every_chunk_of_an_entry_names_its_author_and_time(opted_in, tmp_path):
    """A heading in the text ends the header's reach for the chunker, in a rebuild too."""
    filler = " ".join(["word"] * 600)
    text = f"# Deployment\n\nTuesday {filler}\n\n## Rollback\n\nWednesday {filler}"
    path, _ = await _added_long(opted_in, text)
    created = next(r for r in path.read_text().splitlines() if r.startswith("> created:"))
    engine, storage = opted_in.comp.index_engine, opted_in.comp.storage

    async def rows():
        found = await storage.list_chunks_by_source(path)
        assert len(found) > 1
        for row in found:
            assert "author:Jay" in row.metadata.tags, row.content[:40]
            assert row.created_at.isoformat() == created.removeprefix("> created: ")

    await rows()
    await storage.delete_by_source(path)
    await engine.index_file(path)
    await rows()

    # Outside such a tier the same bytes chunk as they always did.
    other = opted_in.user / "note.md"
    other.write_bytes(path.read_bytes())
    chunks = engine.chunk_content(other, other.read_text(encoding="utf-8"))
    assert any("author:Jay" not in c.metadata.tags for c in chunks)


@pytest.mark.parametrize("change", ["opts out", "breaks"])
async def test_a_marker_that_changes_stops_the_rest_of_a_batch(opted_in, change):
    """Later items would go to a day file, under keys only entry files use."""
    marker = opted_in.root / ".memtomem" / "shared-memory.json"
    index_file = opted_in.comp.index_engine.index_file
    good = marker.read_bytes()

    async def _index(path, **kw):
        stats = await index_file(path, **kw)
        marker.unlink() if change == "opts out" else marker.write_text("{", encoding="utf-8")
        return stats

    with opted_in.monkeypatch.context() as patch:
        patch.setattr(opted_in.comp.index_engine, "index_file", _index)
        result = await _batch_of(opted_in, "a", "b", "c", key="k")
    assert "Saved: [0]" in result and "Not saved: [1, 2]" in result, result
    assert "shared-memory.json" in result
    (one,) = _memories(opted_in.tier)
    marker.write_bytes(good)
    again = await _batch_of(opted_in, "a", "b", "c", key="k")
    assert again.startswith("Batch add complete"), again
    assert len(_memories(opted_in.tier)) == 3 and one in _memories(opted_in.tier)


async def test_a_batch_key_does_not_answer_for_a_named_file(opted_in):
    from helpers import StubCtx
    from memtomem.server.context import AppContext
    from memtomem.server.tools.memory_crud import mem_batch_add

    ctx = StubCtx(AppContext.from_components(opted_in.comp))
    entries = [{"value": "mine"}]
    assert (await mem_batch_add(entries=entries, idempotency_key="k", ctx=ctx)).startswith("Batch")
    result = await mem_batch_add(
        entries=entries,
        file=str(opted_in.tier / "team.md"),
        confirm_project_shared=True,
        idempotency_key="k",
        ctx=ctx,
    )
    assert result.startswith("Error") and "file= cannot be used" in result, result


async def test_a_single_save_that_may_have_landed_keeps_its_key(opted_in):
    append = memory_writer.append_entry

    def _late(*args, **kw):
        append(*args, **kw)
        raise OSError("no space left")

    with opted_in.monkeypatch.context() as patch:
        patch.setattr(memory_writer, "append_entry", _late)
        result = await SURFACES["mcp_add"](opted_in, "once", idempotency_key="k")
    (path,) = _memories(opted_in.tier)
    assert result.startswith("Error") and str(path) in result, result
    again = await SURFACES["mcp_add"](opted_in, "once", idempotency_key="k")
    assert "in progress" in again and _memories(opted_in.tier) == [path]


def test_a_known_tier_is_told_to_index_again_even_when_all_of_it_is_retired(repo):
    assert _init(*SETUP).exit_code == 0
    path = repo / ".memtomem/memories/2026-01-02/2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"{RETIRED_ENTRY_LINE}\n", encoding="utf-8")
    assert "mm index" in _init("--confirm-project-shared").output


# ── a save is confirmed on every surface ─────────────────────────────────


@every_surface
@pytest.mark.parametrize("how", ["emptied", "embedding failed"])
async def test_a_save_that_is_not_confirmed_is_not_a_success(opted_in, surface, how):
    import dataclasses

    engine = opted_in.comp.index_engine
    index_file = engine.index_file

    async def _index(target, **kw):
        if how == "emptied":
            Path(target).write_bytes(b"")
        stats = await index_file(target, **kw)
        return stats if how == "emptied" else dataclasses.replace(stats, errors=(how,))

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    # The CLI builds its own engine.
    opted_in.monkeypatch.setattr(type(engine), "index_file", _of_class(type(engine), how))
    result = await SURFACES[surface](opted_in, "Deploy on Tuesday")
    (path,) = _memories(opted_in.tier)
    assert "onfirmed" in result and str(path) in result, result


def _of_class(cls, how: str):
    import dataclasses

    real = cls.index_file

    async def _index(self, target, **kw):
        if how == "emptied":
            Path(target).write_bytes(b"")
        stats = await real(self, target, **kw)
        return stats if how == "emptied" else dataclasses.replace(stats, errors=(how,))

    return _index


@pytest.mark.parametrize("first", ["free", "pending", "completed"])
async def test_a_stopped_batch_names_every_item_it_did_not_try(opted_in, first):
    """Also when another call holds, or has just finished, the item that met the change."""
    from memtomem.server.tools import memory_crud

    storage, tool = opted_in.comp.storage, memory_crud._BATCH_ITEM_LEDGER
    key = memory_crud._batch_item_key(opted_in.root, "k", None, 0, ("Same", "a", None))
    if first == "pending":
        await storage.idempotency_claim(tool, key)
    add, look = memory_crud._mem_add_core, storage.idempotency_get
    looked: list[str] = []

    async def _finished_after_the_first_look(name, wanted):
        found = await look(name, wanted)
        if wanted == key and not looked:
            looked.append(wanted)
            await storage.idempotency_claim(tool, key)
            await storage.idempotency_complete(tool, key, "Memory added to /x.md")
        return found

    async def _add(*args, **kw):
        (opted_in.root / ".memtomem" / "shared-memory.json").unlink(missing_ok=True)
        if first == "completed":
            opted_in.monkeypatch.setattr(storage, "idempotency_get", _finished_after_the_first_look)
        return await add(*args, **kw)

    opted_in.monkeypatch.setattr(memory_crud, "_mem_add_core", _add)
    result = await _batch_of(opted_in, "a", "b", "c", key="k")
    assert result.startswith("Error: ") and "changed while the batch was saved" in result, result
    assert ("Not saved: [0, 1, 2]" if first == "free" else "Not saved: [1, 2]") in result, result
    assert ("Not confirmed: [0]" in result) == (first == "pending"), result
    assert ("Saved: [0]" in result) == (first == "completed"), result
    assert "with a new idempotency_key" in result and _memories(opted_in.tier) == []


async def test_a_batch_stopped_by_the_marker_asks_for_a_new_key(opted_in):
    """Under the old key the day-file layout would write the saved items again."""
    engine = opted_in.comp.index_engine
    index_file = engine.index_file

    async def _index(target, **kw):
        stats = await index_file(target, **kw)
        (opted_in.root / ".memtomem" / "shared-memory.json").unlink(missing_ok=True)
        return stats

    opted_in.monkeypatch.setattr(engine, "index_file", _index)
    result = await _batch_of(opted_in, "one", "two", key="k")
    assert "Saved: [0]" in result and "Not saved: [1]" in result, result
    assert "with a new idempotency_key" in result and "can be sent again" not in result, result


@every_surface
async def test_a_timeout_after_the_write_is_not_called_a_lock(opted_in, surface):
    cls = type(opted_in.comp.index_engine)

    async def _index(self, target, **kw):
        raise TimeoutError

    opted_in.monkeypatch.setattr(cls, "index_file", _index)
    result = await SURFACES[surface](opted_in, "Deploy on Tuesday")
    (path,) = _memories(opted_in.tier)
    assert str(path) in result and "locked by" not in result, result


async def test_a_stopped_batch_says_what_an_earlier_call_saved(opted_in):
    """Asking for a new key would save the later item a second time."""
    from memtomem.server.tools import memory_crud

    assert "Saved: [1]" in await _batch_of(opted_in, "one", "two", "three", key="k")
    marker = opted_in.root / ".memtomem" / "shared-memory.json"
    peek = type(opted_in.comp.storage).idempotency_peek
    real = memory_crud._mem_add_core
    calls = []

    async def _core(**kw):
        calls.append(kw["content"])
        kw["batch_item"].stop = True
        return "Error: the setup changed", None

    async def _peek(self, tool, key):
        state, stored = await peek(self, tool, key)
        return (
            ("pending", None) if len(calls) and stored and "PENDING" in marks else (state, stored)
        )

    marks: list[str] = []
    assert real and marker.exists()
    opted_in.monkeypatch.setattr(memory_crud, "_mem_add_core", _core)
    opted_in.monkeypatch.setattr(type(opted_in.comp.storage), "idempotency_peek", _peek)
    result = await _batch_of(opted_in, "one", "two", "new", key="k")
    assert calls == ["one"] and "Saved: [1]" in result, result
    assert "Not saved: [0, 2]" in result, result
    calls.clear()
    marks.append("PENDING")
    result = await _batch_of(opted_in, "one", "two", "new", key="k")
    assert "Not confirmed: [1] an earlier call" in result and "Not saved: [0, 2]" in result, result


async def test_a_write_that_may_have_landed_marks_the_session(opted_in):
    from memtomem.server.tools import memory_crud

    marked = []

    async def _mark(_app, session):
        marked.append(session)

    def _cut_off(target, *_a, **_k):
        Path(target).write_bytes(b"## A")
        raise OSError("disk full")

    opted_in.monkeypatch.setattr(memory_crud, "mark_provenance_incomplete", _mark)
    opted_in.monkeypatch.setattr(memory_writer, "append_entry", _cut_off)
    result = await SURFACES["mcp_add"](opted_in, "Deploy on Tuesday")
    assert "Look at the file" in result and marked, result


def test_setup_asks_in_batches_and_about_names_of_any_script(repo, monkeypatch):
    from memtomem.cli import mem_cmd

    tier = repo / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    for n in range(7):
        (tier / f"메모 {n}.md").write_text("text\n", encoding="utf-8")
    (repo / ".gitattributes").write_text('".memtomem/memories/메모 6.md" merge=union\n', "utf-8")
    monkeypatch.setattr(mem_cmd, "_GIT_CHECK_BATCH", 3)
    result = _init(*SETUP)
    assert result.exit_code != 0 and "메모 6.md" in result.output, result.output

    def _denied(_root):
        raise PermissionError("no")

    monkeypatch.setattr(mem_cmd, "_iter_audit_files_fail_closed", _denied)
    assert _init(*SETUP).exit_code != 0


async def test_a_quoted_author_is_nobody_without_one_in_the_header(opted_in):
    path = opted_in.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    created = "> created: 2026-01-02T03:04:05+00:00\n"
    quoted = '> created: 2020-01-01T00:00:00+00:00\n> tags: ["ops", "author:Kim"]\n'
    path.write_text(f"## A\n\n{created}\n{'a ' * 300}\n\n## B\n\n{quoted}\n{'b ' * 300}\n")
    await opted_in.comp.index_engine.index_file(path)
    rows = await opted_in.comp.storage.list_chunks_by_source(path)
    assert any("ops" in row.metadata.tags for row in rows)
    assert not [tag for row in rows for tag in row.metadata.tags if tag.startswith("author:")]


def test_frontmatter_ends_where_the_chunker_ends_it():
    from memtomem.shared_entry import entry_head

    created = "> created: 2026-01-02T03:04:05+00:00"
    assert entry_head(["---", "a: b", "---  ", "## A", "", created, ""]) == (3, 5, 6)


async def test_the_header_of_the_file_decides_over_one_in_its_text(opted_in):
    header = '> created: 2026-01-02T03:04:05+00:00\n> tags: ["author:Jay"]\n'
    quoted = '> created: 2020-01-01T00:00:00+00:00\n> tags: ["ops", "author:Kim"]\n'
    body = f"## A\n\n{header}\n{'text ' * 200}\n\n## B\n\n{quoted}\n{'more ' * 200}\n"
    # An unchanged chunk keeps its stored time, so each text has a file of its own.
    for token, text in (("0" * 12, body), ("1" * 12, f"---\ntitle: x\n---\n{body}")):
        path = opted_in.tier / "2026-01-02" / f"2026-01-02-{token}.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
        await opted_in.comp.index_engine.index_file(path)
        rows = await opted_in.comp.storage.list_chunks_by_source(path)
        assert len(rows) > 1
        for row in rows:
            authors = {tag for tag in row.metadata.tags if tag.startswith("author:")}
            assert authors == {"author:Jay"} and row.created_at.year == 2026
        assert any("ops" in row.metadata.tags for row in rows)


async def test_one_index_pass_reads_the_marker_once(opted_in):
    """A marker that goes between two reads would certify retired text as current."""
    import memtomem.indexing.engine as engine_module

    path = opted_in.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"{RETIRED_ENTRY_LINE}\n\n## A\n\ndeleted text\n", encoding="utf-8")
    answers = [True]
    opted_in.monkeypatch.setattr(
        engine_module, "keeps_entry_file", lambda *_a: answers.pop() if answers else False
    )
    await opted_in.comp.index_engine.index_file(path)
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


def test_a_hashtag_on_the_first_line_is_no_heading():
    from memtomem.shared_entry import entry_head

    created = "> created: 2026-01-02T03:04:05+00:00"
    assert entry_head(["# urgent", "", created, "", "text"]) == (0, 2, 3)
    assert entry_head(["#urgent", "", created, "", "text"]) == (0, 0, 0)


# Not CR: the index reads it as LF.
_OTHER_LINE_BREAKS = "\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


@every_surface
async def test_a_text_that_could_not_be_edited_later_is_refused(opted_in, surface):
    """Its chunks would be read-only: saved, and then neither edited nor deleted."""
    for char in _OTHER_LINE_BREAKS:
        result = await SURFACES[surface](opted_in, f"first{char}second")
        assert result.startswith("Error") and f"U+{ord(char):04X}" in result, result
    assert _memories(opted_in.tier) == []


@every_surface
async def test_without_a_marker_other_line_breaks_are_saved_as_before(project, surface):
    result = await SURFACES[surface](project, "first\u2028second")
    assert not result.startswith("Error") and len(_memories(project.tier)) == 1, result


@surfaces
async def test_an_edit_with_other_line_breaks_can_be_edited_again(opted_in, surface):
    """The rewrite turns them into LF, as in a day file."""
    path, chunk = await _added(opted_in)
    ok, answer = await _edit(opted_in, chunk, f"first{_OTHER_LINE_BREAKS}second", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    assert not set(_OTHER_LINE_BREAKS) & set(new.read_text(encoding="utf-8"))
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(new)
    ok, answer = await _edit(opted_in, chunk, chunk.content + "\nthird", surface)
    assert ok, answer


@surfaces
async def test_a_memory_the_index_had_to_split_is_changed_by_hand(opted_in, surface):
    """The guide's way: save the new text, write the line to the old file, index it."""
    assert not (await SURFACES["mcp_add"](opted_in, "a long line " * 400)).startswith("Error")
    (path,) = _memories(opted_in.tier)
    before = path.read_bytes()
    rows = await opted_in.comp.storage.list_chunks_by_source(path)
    assert len(rows) > 1
    for change in (_edit(opted_in, rows[0], "short", surface), _delete(opted_in, rows[0], surface)):
        ok, answer = await change
        assert not ok and "cannot be rewritten" in answer, answer
    assert _memories(opted_in.tier) == [path] and path.read_bytes() == before

    path.write_bytes(RETIRED)
    await opted_in.comp.index_engine.index_file(path)
    assert await opted_in.comp.storage.list_chunks_by_source(path) == []


@surfaces
async def test_a_text_with_carriage_returns_can_be_edited_and_deleted(opted_in, surface):
    assert not (await SURFACES["mcp_add"](opted_in, "first\r\nsecond\rthird")).startswith("Error")
    (path,) = _memories(opted_in.tier)
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(path)
    ok, answer = await _edit(opted_in, chunk, chunk.content + "\nfourth", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(new)
    ok, answer = await _delete(opted_in, chunk, surface)
    assert ok and new.read_bytes() == RETIRED, answer


@pytest.fixture
def crlf_platform(monkeypatch):
    """Text handles write CRLF for LF, as Windows' text mode does."""
    real_append, real_open = memory_writer._text_appender, memory_writer._open_existing

    def _appender(fd):
        handle = real_append(fd)
        handle.reconfigure(newline="\r\n")
        return handle

    def _open(path, mode, **kw):
        handle = real_open(path, mode, **kw)
        if "b" not in mode:
            handle.reconfigure(newline="\r\n")
        return handle

    monkeypatch.setattr(memory_writer, "_text_appender", _appender)
    monkeypatch.setattr(memory_writer, "_open_existing", _open)


@surfaces
async def test_entry_files_have_lf_where_the_platform_writes_crlf(opted_in, surface, crlf_platform):
    """So that a checkout on any system holds the same bytes."""
    path, chunk = await _added(opted_in, "first\r\nsecond\rthird")
    assert b"first\nsecond\nthird" in path.read_bytes() and b"\r" not in path.read_bytes()
    ok, answer = await _edit(opted_in, chunk, chunk.content + "\r\nfourth", surface)
    assert ok, answer
    (new,) = set(_memories(opted_in.tier)) - {path}
    assert path.read_bytes() == RETIRED
    assert b"third\nfourth" in new.read_bytes() and b"\r" not in new.read_bytes()
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(new)
    ok, answer = await _delete(opted_in, chunk, surface)
    assert ok and new.read_bytes() == RETIRED, answer


@pytest.mark.parametrize("entry", [True, False])
def test_only_entry_files_leave_the_platforms_line_break(opted_in, crlf_platform, entry):
    """A day file of the same tier is appended to and rewritten as before."""
    from memtomem.tools.header_migration import rewrite_entry_headers

    name = "2026-01-02/2026-01-02-0123456789ab.md" if entry else "2026-01-02.md"
    path = opted_in.tier / name
    path.parent.mkdir(exist_ok=True)
    text = "intro\n\n> created: 2026-01-02T00:00:00+00:00\n\n## Example\n\nbody\n"
    judged = memory_writer.read_for_append(path)
    memory_writer.append_blocks(path, [text], judged=judged)
    end = b"\n" if entry else b"\r\n"
    assert path.read_bytes() == text.encode().replace(b"\n", end)
    rewritten = rewrite_entry_headers(path).result
    assert rewritten != text and path.read_bytes() == rewritten.encode().replace(b"\n", end)


async def test_a_delete_answers_in_the_released_words(opted_in):
    path, chunk = await _added(opted_in)
    ok, answer = await _delete(opted_in, chunk)
    assert ok and answer.startswith(f"Memory deleted from {path}\n"), answer
