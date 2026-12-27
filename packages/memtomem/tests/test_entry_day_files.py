"""ADR-0051 §5: day files a repository had before it opted in, and Git reverts.

The rule for all of it: a merge gives the right memories or a conflict. What it
may never give is other memories than either side wrote, without a word.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from memtomem.memory_scope import day_file_declaration, is_entry_file
from memtomem.shared_entry import entry_at
from test_entry_file_changes import (
    HOW,
    _change,
    _combine,
    _delete,
    _edit,
    _git,
    clones,
    surfaces,
)
from test_entry_file_edges import UNION
from test_entry_files import (
    MARKER,
    SETUP,
    _init,
    _mcp_add,
    _memories,
    _write_marker,
    opted_in,
    project,
    repo,
)

# ruff: noqa: F811 -- fixtures imported from the sibling modules
__all__ = ["clones", "opted_in", "project", "repo"]

WIDE = ".memtomem/memories/** merge=union"
NAMES = ("alpha", "beta", "gamma", "delta")


def _text(name: str) -> str:
    return "\n".join(f"{name} line {n} of a memory saved before the setup" for n in range(4))


async def _index_all(p) -> None:
    await p.comp.index_engine.index_path(p.tier, force=True)


async def _live(p) -> list[str]:
    await _index_all(p)
    return sorted(
        [
            c.content
            for f in _memories(p.tier)
            for c in await p.comp.storage.list_chunks_by_source(f)
        ]
    )


async def _day_file_then_setup(clones, *, rule: str = UNION, setup: bool = True, names=NAMES):
    """Two clones of a repository whose day file holds four entries, set up afterwards."""
    ann, bob = await clones(marker=False)
    (first,) = _memories(ann.tier)
    first.unlink()
    ann.monkeypatch.chdir(ann.root)
    for name in names:
        assert not (await _mcp_add(ann, _text(name), title=name, tags=[name])).startswith("Error")
    if setup:
        _write_marker(ann.root, MARKER)
        (ann.root / ".gitattributes").write_text(f"{rule}\n")
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "day file")
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    await _index_all(bob)
    return ann, bob


def _day_file(p) -> Path:
    (day,) = [f for f in _memories(p.tier) if f.parent == p.tier]
    return day


def _said(name: str, who: str | None = None) -> str:
    return f"{_text(name)}\nchanged by {who}" if who else _text(name)


# (what each does to which entry, the memories afterwards or None for a conflict)
CASES = {
    "same: edit, edit": (("beta", "edit"), ("beta", "edit"), ["beta*ann", "beta*bob"]),
    "same: edit, delete": (("beta", "edit"), ("beta", "delete"), ["beta*ann"]),
    "same: delete, delete": (("beta", "delete"), ("beta", "delete"), []),
    "neighbours: edit, edit": (("beta", "edit"), ("gamma", "edit"), None),
    "neighbours: edit, delete": (("beta", "edit"), ("gamma", "delete"), None),
    "neighbours: delete, delete": (("beta", "delete"), ("gamma", "delete"), None),
    "apart: edit, edit": (("alpha", "edit"), ("delta", "edit"), ["alpha*ann", "delta*bob"]),
    "apart: delete, edit": (("alpha", "delete"), ("gamma", "edit"), ["gamma*bob"]),
}


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("case", list(CASES))
async def test_a_day_file_from_before_the_setup_is_never_merged_wrong(clones, how, case):
    ann_does, bob_does, changed = CASES[case]
    ann, bob = await _day_file_then_setup(clones)
    await _change(ann, f"{ann_does[0]} line 0", ann_does[1])
    await _change(bob, f"{bob_does[0]} line 0", bob_does[1])
    merged = _combine(ann.root, bob.root, how)
    assert merged == (changed is not None)
    if changed is None:
        return
    untouched = [n for n in NAMES if n not in (ann_does[0], bob_does[0])]
    want = [_said(n) for n in untouched] + [_said(*c.split("*")) for c in changed]
    assert await _live(ann) == sorted(want)


def _append_like_an_older_version(p, *, amend: bool) -> None:
    """A version that ignores the marker adds to the day file."""
    from memtomem.tools.memory_writer import append_entry, read_for_append

    day = _day_file(p)
    append_entry(day, "appended", title="new", tags=["new"], judged=read_for_append(day))
    _git(p.root, "commit", "-qam", "with an append", *["--amend"] * amend)


@pytest.mark.parametrize("entry", ["first", "middle", "last", "only"])
@pytest.mark.parametrize("acts", ["edit, edit", "edit, delete", "delete, delete", "edit, none"])
@pytest.mark.parametrize("appends", ["", "in its own commit", "in the same commit"])
async def test_when_changes_to_one_entry_of_a_day_file_merge(clones, entry, acts, appends):
    """What the ADR and the guides say: a change to the last entry is next to an append.

    A rebase takes the commits one by one, so it drops bob's change, which ann made
    too, and then finds an append that nobody contradicts.
    """
    names = NAMES[:1] if entry == "only" else NAMES
    name = {"middle": "beta", "last": NAMES[-1]}.get(entry, NAMES[0])
    ann, bob = await _day_file_then_setup(clones, names=names)
    ann_does, bob_does = acts.split(", ")
    if bob_does == "none" and appends != "in its own commit":
        pytest.skip("only one side changes, or there is nothing to put the append into")
    await _change(ann, f"{name} line 0", ann_does)
    if bob_does != "none":
        await _change(bob, f"{name} line 0", bob_does)
    if appends:
        _append_like_an_older_version(bob, amend=appends == "in the same commit")
    start = _git(ann.root, "rev-parse", "HEAD").stdout.strip()
    want = [_said(n) for n in names if n != name] + ["appended"] * bool(appends)
    want += [_said(name, w) for w, d in (("ann", ann_does), ("bob", bob_does)) if d == "edit"]
    for how in ("merge", "rebase", "squash"):
        merged = _combine(ann.root, bob.root, how)
        alone = how == "rebase" and appends == "in its own commit" and bob_does != "none"
        assert merged == (not appends or entry in ("first", "middle") or alone), how
        if merged:
            assert await _live(ann) == sorted(want), how
        _git(ann.root, "rebase", "--abort", check=False)
        _git(ann.root, "reset", "-q", "--hard")
        _git(ann.root, "checkout", "-q", "main")
        _git(ann.root, "reset", "-q", "--hard", start)


async def test_the_wider_rule_merged_day_files_wrong_without_a_word(clones):
    """What was found, kept as the reason for the narrow rule: in place, and the old rule."""
    ann, bob = await _day_file_then_setup(clones, rule=WIDE, setup=False)
    for p in (ann, bob):
        (p.root / ".gitattributes").write_text(f"{WIDE}\n")
        _git(p.root, "add", "-A")
        _git(p.root, "commit", "-qm", "rule")
        await _change(p, "beta line 0", "edit")
    assert _combine(ann.root, bob.root, "merge")
    text = _day_file(ann).read_text(encoding="utf-8")
    assert "changed by ann\nchanged by bob" in text or "changed by bob\nchanged by ann" in text


def test_the_union_rule_covers_entry_files_only(repo):
    assert _init(*SETUP).exit_code == 0
    token = "0123456789ab"
    want = {
        f"2026-01-02/2026-01-02-{token}.md": "union",
        f"2026-01-02/2026-01-02--shared-x-18433f36c5b7778a-{token}.md": "union",
        f"2026-01-02/2026-01-02--18433f36c5b7778a-{token}.md": "union",
        f"2026-01-02/notes-{token}.md": "unspecified",
        f"2026-01-02/2026-01-02--notes-{token}.md": "unspecified",
        "2026-01-02--18433f36c5b7778a.md": "unspecified",
        "2026-01-02.md": "unspecified",
        "2026-01-02--shared-x-18433f36c5b7778a.md": "unspecified",
        f"shared-copies/2026-01-02-{token}.md": "unspecified",
        f"consolidated/2026-01-02-notes-run3-{token}.md": "unspecified",
        "team.md": "unspecified",
    }
    for name, merge in want.items():
        path = f".memtomem/memories/{name}"
        answer = _git(repo, "check-attr", "merge", "--", path).stdout
        assert answer.strip() == f"{path}: merge: {merge}"


def test_setup_replaces_the_wider_rule_and_keeps_the_rest(repo):
    comment = "# memtomem: keep both sides when shared memory changed on two branches"
    (repo / ".gitattributes").write_bytes(
        f"*.png binary\r\n\n{comment}\n{WIDE}\n# mine\n*.txt text\n".encode()
    )
    _write_marker(repo)
    report = json.loads(_init(*SETUP, "--dry-run", "--json").stdout)
    assert report["entry_files"][".gitattributes"] is False
    assert _init(*SETUP).exit_code == 0
    data = (repo / ".gitattributes").read_bytes()
    assert data.startswith(b"*.png binary\r\n\n# mine\n*.txt text\n")
    assert WIDE.encode() not in data and data.count(UNION.encode()) == 1
    assert _init(*SETUP).exit_code == 0
    assert (repo / ".gitattributes").read_bytes() == data


def test_setup_refuses_another_rule_that_unions_day_files(repo):
    (repo / ".gitattributes").write_text("*.md merge=union\n")
    result = _init(*SETUP)
    assert result.exit_code != 0 and "without a conflict" in result.output, result.output


# ── one entry leaves its day file ────────────────────────────────────────


async def _day_file_opted_in(p, namespace: str = "shared:proj") -> Path:
    for name in NAMES:
        await _mcp_add(p, _text(name), title=name, tags=[name], namespace=namespace)
    (day,) = _memories(p.tier)
    _write_marker(p.root)
    return day


async def _chunk_of(p, path: Path, needle: str):
    (chunk,) = [c for c in await p.comp.storage.list_chunks_by_source(path) if needle in c.content]
    return chunk


def _beta(text: str) -> str:
    return text[text.index("\n## beta") : text.index("\n## gamma")]


@surfaces
# The name of the second one's day file is its digest alone.
@pytest.mark.parametrize("namespace", ["shared:proj", "한국어"])
async def test_an_edited_entry_leaves_its_day_file(project, surface, namespace):
    day = await _day_file_opted_in(project, namespace)
    before = day.read_text(encoding="utf-8")
    beta = _beta(before)
    ok, answer = await _edit(
        project, await _chunk_of(project, day, "beta line 0"), "beta, new", surface
    )
    assert ok, answer
    assert day.read_text(encoding="utf-8") == before.replace(beta, "")
    (new,) = set(_memories(project.tier)) - {day}
    assert is_entry_file(new) and new.name.startswith(day.stem)
    assert day_file_declaration(new)[0] == (namespace if namespace.isascii() else None)
    assert new.read_text(encoding="utf-8") == beta.replace(_text("beta"), "beta, new")
    (row,) = await project.comp.storage.list_chunks_by_source(new)
    assert (row.content, row.metadata.namespace) == ("beta, new", namespace)
    # Nobody knows who wrote it, so nobody is named.
    assert set(row.metadata.tags) == {"beta"}
    if surface == "web":
        assert "beta, new" in answer
    rest = await project.comp.storage.list_chunks_by_source(day)
    assert sorted(c.content for c in rest) == sorted(map(_text, ("alpha", "gamma", "delta")))


@surfaces
async def test_a_deleted_entry_leaves_the_same_day_file_as_an_edited_one(project, surface):
    day = await _day_file_opted_in(project)
    before = day.read_text(encoding="utf-8")
    ok, answer = await _delete(project, await _chunk_of(project, day, "beta line 0"), surface)
    assert ok, answer
    assert day.read_text(encoding="utf-8") == before.replace(_beta(before), "")
    assert _memories(project.tier) == [day]
    rest = await project.comp.storage.list_chunks_by_source(day)
    assert len(rest) == 3


@surfaces
@pytest.mark.parametrize("act", ["edit", "delete"])
async def test_a_day_file_keeps_its_other_entries_when_its_write_is_cut_off(project, surface, act):
    import memtomem.tools.entry_replacement as entry_replacement_module

    day = await _day_file_opted_in(project)
    before = day.read_bytes()

    def _cut_off(path, *_args):
        path.write_bytes(before[:40])
        raise OSError("disk full")

    project.monkeypatch.setattr(entry_replacement_module, "rewrite_whole_file", _cut_off)
    chunk = await _chunk_of(project, day, "beta line 0")
    ok, answer = (
        await _edit(project, chunk, "beta, new", surface)
        if act == "edit"
        else await _delete(project, chunk, surface)
    )
    assert not ok, answer
    assert day.read_bytes() == before


async def test_text_that_is_not_one_entry_is_edited_in_place(project):
    day = project.tier / "2026-01-02.md"
    day.write_text("# Notes by hand\n\nsome text\n", encoding="utf-8")
    await project.comp.index_engine.index_file(day)
    _write_marker(project.root)
    (chunk,) = await project.comp.storage.list_chunks_by_source(day)
    ok, answer = await _edit(project, chunk, "other text")
    assert ok, answer
    assert day.read_text(encoding="utf-8") == "# Notes by hand\n\nother text\n"
    assert _memories(project.tier) == [day]


WHEN = "> created: 2026-01-02T03:04:05+00:00"


def test_the_entry_at_a_line_of_a_day_file():
    first = f"\n## A\n\n{WHEN}\n\ntext\n\n## no entry\n\nmore\n"
    second = f"\n## B\n\n{WHEN}\n\n```\n## C\n\n{WHEN}\n```\n"
    text = first + second
    rows = text.split("\n")
    for needle, want in (("text", first), ("more", first), ("## B", second), ("```", second)):
        at = rows.index(needle) + 1
        span = entry_at(text, at, at)
        assert span is not None and text[span.start : span.end] == want, needle
    b = rows.index("## B") + 1
    # A chunk ends with the empty line before the next heading.
    assert entry_at(text, 2, b - 1) is not None
    assert entry_at(text, 2, b) is None
    assert entry_at(f"a note\n{text}", 3, 3) is None


def _mm(home: Path, cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    import os
    import sys

    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "MEMTOMEM_EMBEDDING__PROVIDER": "none",
        "PYTHONIOENCODING": "utf-8",
        "COLUMNS": "400",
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


SHARED = ("--scope", "project_shared", "--confirm-project-shared")
# ── reverts ──────────────────────────────────────────────────────────────


async def _entry_repo(clones):
    ann, bob = await clones()
    (ann.root / ".gitattributes").write_text(f"{UNION}\n")
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "rule")
    ann.monkeypatch.chdir(ann.root)
    result = await _mcp_add(ann, "the memory")
    assert not result.startswith("Error"), result
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "add")
    return ann, bob


def _revert(root: Path, what: str = "HEAD", *args: str) -> bool:
    done = _git(root, "revert", "--no-edit", *args, what, check=False)
    return done.returncode == 0


async def _mine(p) -> list[str]:
    return [t for t in await _live(p) if t.startswith("the memory")]


EDITED = "the memory\nchanged by ann"


@pytest.mark.parametrize(
    ("change", "after", "reverted"),
    [
        (None, ["the memory"], []),
        ("edit", [EDITED], ["the memory"]),
        ("delete", [], ["the memory"]),
    ],
)
async def test_a_revert_and_the_revert_of_it(clones, change, after, reverted):
    ann, _bob = await _entry_repo(clones)
    if change:
        await _index_all(ann)
        await _change(ann, "the memory", change)
    assert await _mine(ann) == after
    assert _revert(ann.root)
    assert await _mine(ann) == reverted
    assert _revert(ann.root)
    assert await _mine(ann) == after


@pytest.mark.parametrize("later", ["edit", "delete"])
@pytest.mark.parametrize("first", ["add", "edit"])
async def test_reverting_what_was_changed_since_conflicts(clones, first, later):
    """The commit's file holds the retired line by now. Git asks, and nothing is lost."""
    ann, _bob = await _entry_repo(clones)
    await _index_all(ann)
    if first == "edit":
        await _change(ann, "the memory", "edit")
    commit = _git(ann.root, "rev-parse", "HEAD").stdout.strip()
    await _change(ann, "the memory", later)
    before = await _mine(ann)
    assert not _revert(ann.root, commit)
    _git(ann.root, "revert", "--abort")
    assert await _mine(ann) == before


@pytest.mark.parametrize("change", ["edit", "delete"])
async def test_reverting_a_merge_and_that_revert(clones, change):
    ann, bob = await _entry_repo(clones)
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    await _index_all(bob)
    await _change(bob, "the memory", change)
    _git(ann.root, "commit", "-q", "--allow-empty", "-m", "so that it is a merge")
    assert _combine(ann.root, bob.root, "merge")
    after = await _mine(ann)
    assert after == ([] if change == "delete" else ["the memory\nchanged by bob"])
    assert _revert(ann.root, "HEAD", "-m", "1")
    assert await _mine(ann) == ["the memory"]
    assert _revert(ann.root)
    assert await _mine(ann) == after


@pytest.mark.parametrize("undo", ["revert on the branch", "revert the squash", "delete"])
async def test_undoing_an_add_after_its_branch_was_squash_merged(clones, undo):
    """The documented limit, and the two ways the guide names instead."""
    ann, _bob = await _entry_repo(clones)
    _git(ann.root, "branch", "feature")
    _git(ann.root, "reset", "-q", "--hard", "HEAD~1")
    _git(ann.root, "merge", "-q", "--squash", "feature")
    _git(ann.root, "commit", "-qm", "squash")
    if undo == "revert the squash":
        assert _revert(ann.root)
        assert await _mine(ann) == []
        return
    _git(ann.root, "checkout", "-q", "feature")
    if undo == "delete":
        await _index_all(ann)
        await _change(ann, "the memory", "delete")
    else:
        assert _revert(ann.root)
    assert await _mine(ann) == []
    _git(ann.root, "checkout", "-q", "main")
    assert _git(ann.root, "merge", "-q", "--squash", "feature", check=False).returncode == 0
    assert await _mine(ann) == (["the memory"] if undo == "revert on the branch" else [])


async def test_reverting_one_of_two_edits_brings_the_original_back_beside_the_other(clones):
    """The documented limit: both edits retired one file, and the revert restores it."""
    ann, bob = await _entry_repo(clones)
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    for p in (ann, bob):
        await _index_all(p)
        await _change(p, "the memory", "edit")
    commit = _git(ann.root, "rev-parse", "HEAD").stdout.strip()
    assert _combine(ann.root, bob.root, "merge")
    assert len(await _mine(ann)) == 2
    assert _revert(ann.root, commit)
    assert await _mine(ann) == ["the memory", "the memory\nchanged by bob"]


async def test_reverting_one_of_two_deletes_brings_the_memory_back(clones):
    """The documented limit, after both deletes landed."""
    ann, bob = await _entry_repo(clones)
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    for p in (ann, bob):
        await _index_all(p)
        await _change(p, "the memory", "delete")
    commit = _git(ann.root, "rev-parse", "HEAD").stdout.strip()
    assert _combine(ann.root, bob.root, "merge")
    assert await _mine(ann) == []
    assert _revert(ann.root, commit)
    assert await _mine(ann) == ["the memory"]


PULLS = {
    "merge": ["merge", "-q", "--no-edit"],
    "rebase": ["rebase", "-q"],
    "rebase, keeping picks": ["rebase", "-q", "--reapply-cherry-picks"],
}


@pytest.mark.parametrize("pull", list(PULLS))
async def test_a_revert_and_its_revert_meet_the_squash_of_the_branch(clones, pull):
    """The documented limit: a plain rebase skips the commits main has, and keeps the revert."""
    ann, _bob = await _entry_repo(clones)
    assert _revert(ann.root)
    assert _revert(ann.root)
    _git(ann.root, "branch", "feature")
    _git(ann.root, "reset", "-q", "--hard", "HEAD~3")
    _git(ann.root, "merge", "-q", "--squash", "feature")
    _git(ann.root, "commit", "-qm", "squash")
    assert await _mine(ann) == ["the memory"]
    _git(ann.root, "checkout", "-q", "feature")
    done = _git(ann.root, *PULLS[pull], "main", check=False)
    assert done.returncode == 0, done.stdout + done.stderr
    assert await _mine(ann) == ([] if pull == "rebase" else ["the memory"])


@pytest.mark.parametrize("pull", [*PULLS, "merge, then rebase"])
@pytest.mark.parametrize("theirs", ["edit", "delete"])
async def test_a_reverted_change_meets_a_teammates_change(clones, pull, theirs):
    """The documented limit: any rebase replays the revert over the teammate's change.

    One after a merge does too, because it drops the merge.
    """
    ann, bob = await _entry_repo(clones)
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    for p in (ann, bob):
        await _index_all(p)
    await _change(ann, "the memory", "edit")
    assert _revert(ann.root)
    await _change(bob, "the memory", theirs)
    _git(ann.root, "fetch", "-q", str(bob.root), "+main:bob")
    for step in pull.split(", then ") if pull not in PULLS else [pull]:
        done = _git(ann.root, *PULLS[step], "bob", check=False)
        assert done.returncode == 0, done.stdout + done.stderr
    kept = ["the memory\nchanged by bob"] if theirs == "edit" else []
    assert await _mine(ann) == ([] if pull == "merge" else ["the memory"]) + kept


# ── a teammate on a version that does not know the layout ────────────────

OLDER = "a03fb638c"


@pytest.fixture(scope="module")
def older_source(tmp_path_factory):
    """The last commit before the layout, taken from this repository's history."""
    here = Path(__file__).resolve().parent
    archive = subprocess.run(
        ["git", "-C", str(here), "archive", f"{OLDER}:packages/memtomem/src"],
        capture_output=True,
        check=False,
    )
    if archive.returncode != 0:
        pytest.skip(f"{OLDER} is not in this checkout's history")
    source = tmp_path_factory.mktemp("older")
    subprocess.run(["tar", "-x", "-C", str(source)], input=archive.stdout, check=True)
    return source


EDIT_WITH_AN_OLDER_VERSION = """
import asyncio, sys
from pathlib import Path
from types import SimpleNamespace
from memtomem.config import Mem2MemConfig
from memtomem.server.component_factory import close_components, create_components
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
import memtomem

assert not (Path(memtomem.__file__).parent / "shared_entry.py").exists()
root, needle = Path(sys.argv[1]), sys.argv[2]
tier = root / ".memtomem" / "memories"

async def main():
    config = Mem2MemConfig()
    config.storage.sqlite_path = root.parent / "older.db"
    config.indexing.memory_dirs = [root.parent / "older-user"]
    config.indexing.project_memory_dirs = [tier]
    config.embedding.dimension = 1024
    config.search.enable_dense = False
    config.indexing.memory_dirs[0].mkdir()
    comp = await create_components(config, load_ambient_config=False)
    app = AppContext.from_components(comp)
    async def _app(_ctx):
        return app
    memory_crud._get_app_initialized = _app
    await comp.index_engine.index_path(tier)
    (chunk,) = [c async for c in _found(comp, needle)]
    print(await memory_crud.mem_edit(
        chunk_id=str(chunk.id), new_content=chunk.content + "\\nchanged with an older version",
        confirm_project_shared=True,
    ))
    await close_components(comp)

async def _found(comp, needle):
    for f in tier.rglob("*.md"):
        for c in await comp.storage.list_chunks_by_source(f):
            if needle in c.content:
                yield c

asyncio.run(main())
"""


@pytest.mark.parametrize("ann_does", ["edit", "delete"])
async def test_an_older_versions_edit_is_reported_when_the_line_wins(
    clones, older_source, tmp_path, ann_does
):
    """The merge is clean and the older edit is not searched. It must not go without a word."""
    import os
    import sys

    from click.testing import CliRunner

    from memtomem.memory_scope import retired_entry_text

    ann, bob = await _entry_repo(clones)
    _git(bob.root, "pull", "-q", str(ann.root), "main")
    await _index_all(ann)
    await _change(ann, "the memory", ann_does)
    done = subprocess.run(
        [sys.executable, "-c", EDIT_WITH_AN_OLDER_VERSION, str(bob.root), "the memory"],
        cwd=bob.root,
        env={**os.environ, "PYTHONPATH": str(older_source)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "Memory updated in" in done.stdout, done.stdout + done.stderr
    _git(bob.root, "commit", "-qam", "edit with an older version")
    assert _combine(ann.root, bob.root, "merge")

    (held,) = [
        f for f in _memories(ann.tier) if "older version" in retired_entry_text(f.read_text())
    ]
    stats = await ann.comp.index_engine.index_path(ann.tier)
    assert stats.retired_files_with_text == 1
    assert "older version" not in "".join(await _live(ann))

    # Reading the state again is all ``mm mem init`` does here, and it names the file.
    from memtomem.cli import cli

    before = held.read_bytes()
    said = CliRunner().invoke(cli, ["mem", "init", *SHARED])
    assert said.exit_code == 0, said.output
    assert "still hold text" in said.output and held.name in said.output.replace("\n", "")
    assert held.read_bytes() == before
    report = CliRunner().invoke(cli, ["mem", "init", *SHARED, "--dry-run", "--json"])
    assert json.loads(report.stdout)["replaced_with_text"] == [
        held.relative_to(ann.tier).as_posix()
    ]


async def test_an_ordinary_replaced_file_is_not_reported(opted_in):
    from memtomem.memory_scope import retired_entry_text

    await _mcp_add(opted_in, "the memory")
    (path,) = _memories(opted_in.tier)
    (chunk,) = await opted_in.comp.storage.list_chunks_by_source(path)
    assert (await _delete(opted_in, chunk))[0]
    assert retired_entry_text(path.read_text()) == ""
    stats = await opted_in.comp.index_engine.index_path(opted_in.tier)
    assert stats.retired_files_with_text == 0


async def test_a_reverted_delete_stays_hidden_after_a_second_squash_until_the_line_goes(
    clones, tmp_path
):
    """The documented limit, and the guide's way back with the commands it names."""
    from memtomem.memory_scope import RETIRED_ENTRY_LINE

    ann, _bob = await _entry_repo(clones)
    _git(ann.root, "branch", "feature")
    _git(ann.root, "reset", "-q", "--hard", "HEAD~1")
    _git(ann.root, "merge", "-q", "--squash", "feature")
    _git(ann.root, "commit", "-qm", "squash")
    await _index_all(ann)
    await _change(ann, "the memory", "delete")
    _git(ann.root, "checkout", "-q", "feature")
    assert not (await _mcp_add(ann, "another one")).startswith("Error")
    _git(ann.root, "add", "-A")
    _git(ann.root, "commit", "-qm", "more")
    _git(ann.root, "checkout", "-q", "main")
    deleted = _git(ann.root, "rev-parse", "HEAD").stdout.strip()
    _git(ann.root, "merge", "-q", "--squash", "feature")
    _git(ann.root, "commit", "-qm", "squash again")
    # No conflict: the revert finds the text there already, so git has nothing to commit.
    done = _git(ann.root, "revert", "--no-edit", deleted, check=False)
    assert "nothing to commit" in done.stdout and "CONFLICT" not in done.stdout, done.stdout
    assert await _mine(ann) == []

    home = tmp_path / "mm-home"
    said = " ".join(_mm(home, ann.root, "mem", "init", *SHARED).stdout.split())
    (held,) = [f for f in _memories(ann.tier) if "the memory" in f.read_text(encoding="utf-8")]
    assert "still hold text" in said and held.name in said.replace(" ", ""), said
    said = " ".join(_mm(home, ann.root, "index", ".memtomem/memories").stdout.split())
    assert "Still holds text: 1 replaced shared memory" in said, said

    rows = held.read_text(encoding="utf-8").splitlines(keepends=True)
    kept = [row for row in rows if row.strip() != RETIRED_ENTRY_LINE]
    assert len(kept) == len(rows) - 1
    held.write_text("".join(kept), encoding="utf-8")
    _git(ann.root, "commit", "-qam", "restore")
    done = _mm(home, ann.root, "index", ".memtomem/memories")
    assert done.returncode == 0 and "Still holds text" not in done.stdout, done.stdout
    assert "the memory" in _mm(home, ann.root, "recall").stdout
    assert await _mine(ann) == ["the memory"]


async def test_an_index_pass_says_that_a_replaced_file_still_holds_text(repo, tmp_path):
    from memtomem.memory_scope import RETIRED_ENTRY_LINE

    home = tmp_path / "home"
    assert _mm(home, repo, "mem", "init", *SHARED, "--entry-files").returncode == 0
    path = repo / ".memtomem/memories/2026-01-02/2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"{RETIRED_ENTRY_LINE}\n\n## A\n\n{WHEN}\n\ntext\n")
    said = _mm(home, repo, "index", str(path.parent.parent)).stdout
    assert "Still holds text: 1 replaced shared memory" in " ".join(said.split()), said


async def test_mem_index_says_it_too(opted_in):
    from helpers import StubCtx
    from memtomem.memory_scope import RETIRED_ENTRY_LINE
    from memtomem.server.context import AppContext
    from memtomem.server.tools.indexing import mem_index

    path = opted_in.tier / "2026-01-02" / "2026-01-02-0123456789ab.md"
    path.parent.mkdir()
    path.write_text(f"{RETIRED_ENTRY_LINE}\n\n## A\n\n{WHEN}\n\ntext\n")
    ctx = StubCtx(AppContext.from_components(opted_in.comp))
    assert "Still holds text: 1" in await mem_index(path=str(opted_in.tier), ctx=ctx)
