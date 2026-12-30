"""A registered project's linked git worktrees resolve to that project (#3948).

Path containment is judged first. Only a path that no registered root contains is
looked up in the worktree lists of the registered main checkouts, so a worktree
beside its main checkout shares the main checkout's project memory. The fixtures
run real ``git``: the rule reads what git writes.

Tests under "The new answer" and "The trust boundary" need the lookup. Tests
under "Answers that do not change" pin what it must not grant: with the lookup
switched off (the fallback in ``_resolve_project_context_from_dirs`` removed)
the first two groups fail and this one still passes. The module itself cannot
be collected on the revision before the change, which has neither the lookup
nor ``link_worktrees``.
"""

from __future__ import annotations

import json
import errno
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from helpers import StubCtx
from memtomem.errors import ProjectContextUnresolved, ProjectWorktreesUnreadable
from memtomem.indexing import dir_stats
from memtomem.indexing.dir_stats import _GITFILE_PREFIX, _marker_path, linked_worktree_main_root
from memtomem.runtime.project_context import (
    is_linked_worktree_top,
    DirectoryProject,
    _resolve_project_context_from_dirs,
    _resolve_project_context_root,
    project_of_directory,
)
from memtomem.server import context as server_context
from memtomem.server.context import AppContext
from memtomem.server.health_checks import check_full_health_report
from memtomem.server.tools.memory_crud import mem_add
from memtomem.server.tools.project_bind import mem_project_bind
from memtomem.server.tools.search import mem_search
from memtomem.server.tools.status_config import collect_status_report, mem_status
from memtomem.server.tools.update_coverage import mem_update_coverage
from memtomem.server.tools.why import mem_why

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs a git binary")

POSIX_SYMLINKS = pytest.mark.skipif(sys.platform == "win32", reason="needs unprivileged symlinks")
UNREADABLE = pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs an entry this user cannot read",
)

SHAS = [f"{i:040x}" for i in range(1, 4)]


def run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=60
    )


def make_repo(base: Path, name: str) -> Path:
    """A checkout with one commit; returns its resolved root."""
    root = base / name
    root.mkdir(parents=True)
    run("init", "-q", ".", cwd=root)
    run("config", "user.email", "t@example.invalid", cwd=root)
    run("config", "user.name", "t", cwd=root)
    (root / "a.md").write_text("# main\n", encoding="utf-8")
    run("add", "a.md", cwd=root)
    run("commit", "-qm", "init", cwd=root)
    return root.resolve()


def register(root: Path, leaf: str = "memories.local") -> Path:
    tier = root / ".memtomem" / leaf
    tier.mkdir(parents=True, exist_ok=True)
    return tier


def add_worktree(repo: Path, path: Path, branch: str, *options: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    run("worktree", "add", "-q", *options, str(path), "-b", branch, cwd=repo)
    return path.resolve()


@pytest.fixture
def base(tmp_path: Path) -> Path:
    return tmp_path.resolve()


@pytest.fixture
def main(base: Path) -> Path:
    return make_repo(base, "main")


@pytest.fixture
def tier(main: Path) -> Path:
    return register(main)


@pytest.fixture
def sibling(base: Path, main: Path) -> Path:
    """A linked worktree of ``main`` beside it, with a subdirectory."""
    top = add_worktree(main, base / "trees" / "topic", "topic")
    (top / "src").mkdir()
    return top


def resolve(dirs, anchor: Path, **kwargs) -> Path | None:
    return _resolve_project_context_from_dirs(dirs, anchor=anchor, **kwargs)


# ---------------------------------------------------------------------------
# The new answer
# ---------------------------------------------------------------------------


def test_worktree_beside_a_registered_main_checkout_resolves_to_it(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert resolve([tier], sibling) == main
    assert resolve([tier], sibling / "src") == main
    assert resolve([tier], sibling, scope="project_local") == main

    monkeypatch.chdir(sibling / "src")
    assert _resolve_project_context_from_dirs([tier]) == main


def test_worktree_written_with_relative_paths(base: Path, main: Path, tier: Path) -> None:
    try:
        top = add_worktree(main, base / "trees" / "rel", "rel", "--relative-paths")
    except subprocess.CalledProcessError as exc:
        # Skip only for the option this test is about; any other failure is a
        # broken fixture.
        if "--relative-paths" not in (exc.stderr or ""):
            raise
        pytest.skip("this git does not support worktree add --relative-paths")
    backlink = (main / ".git" / "worktrees" / "rel" / "gitdir").read_text(encoding="utf-8")
    assert not Path(backlink.strip()).is_absolute()

    assert resolve([tier], top) == main


def test_relative_backlink_and_marker_written_by_hand(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """The relative form, for a git that cannot write it."""
    admin = main / ".git" / "worktrees" / "topic"
    (admin / "gitdir").write_text(
        os.path.relpath(sibling / ".git", admin) + "\n", encoding="utf-8", newline=""
    )
    # Replaced, not rewritten: git hides this file on Windows, and a hidden
    # file cannot be opened there for writing.
    (sibling / ".git").unlink()
    (sibling / ".git").write_text(
        "gitdir: " + os.path.relpath(admin, sibling) + "\n", encoding="utf-8", newline=""
    )

    assert resolve([tier], sibling / "src") == main


def test_worktree_made_from_a_worktree(base: Path, main: Path, tier: Path, sibling: Path) -> None:
    second = add_worktree(sibling, base / "trees" / "second", "second")

    assert resolve([tier], second) == main


@POSIX_SYMLINKS
def test_worktree_reached_through_a_symlinked_parent(base: Path, main: Path, tier: Path) -> None:
    (base / "real").mkdir()
    (base / "link").symlink_to(base / "real", target_is_directory=True)
    run("worktree", "add", "-q", str(base / "link" / "wt"), "-b", "linked", cwd=main)

    assert resolve([tier], base / "link" / "wt") == main
    assert resolve([tier], base / "real" / "wt") == main


def test_worktree_whose_path_is_not_ascii(base: Path, main: Path, tier: Path) -> None:
    # The trailing space is for POSIX only: git refuses such a name on Windows.
    parent = "나무" if sys.platform == "win32" else "나무 "
    top = add_worktree(main, base / parent / "가지", "named")

    assert resolve([tier], top) == main


def test_the_deepest_worktree_wins(base: Path, main: Path, tier: Path, sibling: Path) -> None:
    """Another registered repository's worktree inside this one's worktree."""
    other = make_repo(base, "other")
    other_tier = register(other)
    inner = add_worktree(other, sibling / "vendor" / "other", "inner")

    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, inner) == other
        assert resolve(dirs, sibling / "src") == main


def test_a_reused_path_belongs_to_the_repository_whose_worktree_it_is_now(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """Both repositories list the path; only one administration directory is named back."""
    shutil.rmtree(sibling)
    other = make_repo(base, "other")
    other_tier = register(other)
    add_worktree(other, sibling, "reuse")

    assert resolve([tier, other_tier], sibling) == other
    assert resolve([other_tier, tier], sibling) == other


def test_a_path_that_does_not_exist_is_judged_by_its_spelling(
    main: Path, tier: Path, sibling: Path
) -> None:
    """As under a registered root: non-strict by default, strict for a project-tier scope."""
    missing = sibling / "gone" / "deeper"

    assert resolve([tier], missing) == main
    with pytest.raises(ProjectContextUnresolved):
        resolve([tier], missing, scope="project_local")


def test_both_tiers_of_one_project_read_its_worktree_list_once(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = register(main, "memories")
    listed: list[str] = []
    real_scandir = os.scandir

    def counting(path):
        listed.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(dir_stats.os, "scandir", counting)

    assert resolve([tier, shared], sibling) == main
    assert listed == [str(main / ".git" / "worktrees")]


@pytest.fixture
def sibling_app(bm25_only_components, main, tier, sibling, monkeypatch):
    """An app whose cwd is the sibling worktree; yields (app, ctx)."""
    comp, _mem_dir = bm25_only_components
    comp.config.indexing.project_memory_dirs = [tier]
    monkeypatch.chdir(sibling)
    app = AppContext.from_components(comp)
    return app, StubCtx(app)


@pytest.mark.asyncio
async def test_project_local_memory_is_shared_with_the_main_checkout(
    sibling_app, main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, ctx = sibling_app
    assert _resolve_project_context_root(app) == main

    added = await mem_add(
        content="the worktree records this decision about the ledger",
        title="Worktree decision",
        scope="project_local",
        ctx=ctx,
    )
    assert not added.startswith("Error"), added
    assert list(tier.rglob("*.md")), "the write did not land in the main checkout's tier"
    assert not (sibling / ".memtomem").exists()

    monkeypatch.chdir(main)
    found = json.loads(
        await mem_search(
            query="worktree records decision ledger",
            scope="project_local",
            output_format="structured",
            ctx=ctx,
        )
    )
    assert [hit for hit in found["results"] if "ledger" in hit["content"]], found


@pytest.mark.asyncio
async def test_update_coverage_names_the_main_checkout(sibling_app, main: Path) -> None:
    _app, ctx = sibling_app

    out = await mem_update_coverage(shas=SHAS, ctx=ctx)

    assert out.splitlines()[0] == f"project_root: {main}"


@pytest.mark.asyncio
async def test_status_names_the_worktree_on_its_own_line(sibling_app, main: Path) -> None:
    app, ctx = sibling_app

    data = await collect_status_report(app)
    text = await mem_status(ctx=ctx)

    assert data["runtime"]["project_context_root"] == str(main)
    assert data["runtime"]["project_context_source"] == "linked_worktree"
    [root_line] = [line for line in text.splitlines() if line.startswith("Project root:")]
    # Workflows read this line as a path with at most a trailing `` (bound)``.
    assert root_line.endswith(main.name), root_line
    [worktree_line] = [line for line in text.splitlines() if line.startswith("Linked worktree:")]
    assert "main checkout" in worktree_line


@pytest.mark.asyncio
async def test_health_snapshot_follows_the_worktree(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(sibling)
    report = {"sessions": {"available": False}}
    storage = SimpleNamespace(get_health_report=AsyncMock(return_value=report))
    config = SimpleNamespace(indexing=SimpleNamespace(project_memory_dirs=[tier]))
    app = SimpleNamespace(storage=storage, config=config, bound_project_root=None)

    try:
        await check_full_health_report(app)  # type: ignore[arg-type]
    except (KeyError, TypeError):
        # The stub report is not a full one; the lookup it was called with is
        # what this test is about.
        pass
    assert storage.get_health_report.await_args.kwargs == {"project_context_root": main}


@pytest.mark.asyncio
async def test_bind_cannot_move_a_server_out_of_its_worktree_project(
    bm25_only_components, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    """The server's own directory is judged the way its reads judge it."""
    comp, _mem_dir = bm25_only_components
    other = make_repo(base, "other")
    comp.config.indexing.project_memory_dirs = [tier, register(other)]
    monkeypatch.setattr(server_context, "_server_transport", "stdio")
    monkeypatch.chdir(sibling)
    app = AppContext.from_components(comp)

    out = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))

    assert out.startswith("Error: this server's working directory is already in project"), out
    assert str(main) in out
    assert app.bound_project_root is None


# ---------------------------------------------------------------------------
# Answers that do not change
# ---------------------------------------------------------------------------


def test_containment_decides_before_any_worktree_is_looked_up(
    main: Path, tier: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    nested = add_worktree(main, main / ".claude" / "worktrees" / "wt", "nested")

    def refuse(*_args, **_kwargs):
        raise AssertionError("the worktree lookup ran for a path a registered root contains")

    monkeypatch.setattr(dir_stats, "linked_worktree_main_root", refuse)

    assert resolve([tier], nested) == main
    assert resolve([tier], main / "a.md") == main


def test_no_registration_reads_nothing(sibling: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("the worktree lookup ran with nothing registered")

    monkeypatch.setattr(dir_stats, "linked_worktree_main_root", refuse)

    assert resolve([], sibling) is None


def test_a_worktree_with_its_own_tier_keeps_its_own_project(
    main: Path, tier: Path, sibling: Path
) -> None:
    own = register(sibling)

    assert resolve([tier, own], sibling / "src") == sibling
    assert resolve([own, tier], sibling / "src") == sibling


def test_a_registered_directory_that_contains_the_worktree_wins(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    trees = register(base / "trees")

    assert resolve([tier, trees], sibling) == base / "trees"


def test_a_registered_ancestor_of_an_unregistered_main_checkout_grants_nothing(
    base: Path,
) -> None:
    workspace = base / "workspace"
    repo = make_repo(workspace, "repo")
    above = register(workspace)
    top = add_worktree(repo, base / "scratch" / "topic", "topic")

    assert resolve([above], repo) == workspace
    assert resolve([above], top) is None


def test_a_tier_registered_in_a_subdirectory_of_the_repository_grants_nothing(
    base: Path, main: Path, sibling: Path
) -> None:
    (main / "pkg").mkdir()
    inside = register(main / "pkg")

    assert resolve([inside], sibling) is None


def test_a_registered_worktree_does_not_answer_for_its_repository(
    base: Path, main: Path, sibling: Path
) -> None:
    """Only a main checkout lists worktrees; ``sibling/.git`` is a file."""
    own = register(sibling)
    second = add_worktree(main, base / "trees" / "second", "second")

    assert resolve([own], second) is None


def test_link_worktrees_off_is_containment_alone(main: Path, tier: Path, sibling: Path) -> None:
    assert resolve([tier], sibling, link_worktrees=False) is None
    assert resolve([tier], main, link_worktrees=False) == main


def test_a_deleted_worktree_whose_path_holds_something_else(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """Not pruned, so git still lists the path; what is there now is not the worktree."""
    shutil.rmtree(sibling)
    assert (main / ".git" / "worktrees" / "topic" / "gitdir").is_file()

    assert resolve([tier], sibling) is None

    sibling.mkdir()
    assert resolve([tier], sibling) is None

    run("init", "-q", ".", cwd=sibling)
    assert resolve([tier], sibling) is None


def test_a_deleted_worktree_whose_path_is_now_another_repository_s_worktree(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    shutil.rmtree(sibling)
    other = make_repo(base, "other")
    add_worktree(other, sibling, "reuse")

    assert resolve([tier], sibling) is None


def test_a_moved_worktree_that_was_not_repaired(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    moved = base / "elsewhere"
    shutil.move(str(sibling), str(moved))

    assert resolve([tier], moved) is None
    assert resolve([tier], sibling) is None


def test_a_copied_git_file_claims_nothing(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """The registered repository does not list the copy's directory."""
    copy = base / "copy"
    copy.mkdir()
    shutil.copyfile(sibling / ".git", copy / ".git")

    assert resolve([tier], copy) is None


@POSIX_SYMLINKS
def test_a_git_symlink_to_a_worktree_s_marker_claims_nothing(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    alias = base / "alias"
    alias.mkdir()
    (alias / ".git").symlink_to(sibling / ".git")

    assert resolve([tier], alias) is None


def test_what_is_certainly_not_a_worktree_is_no_project_under_a_project_tier_scope(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """Absent is an answer; only "there, and unreadable" is not (see the next group)."""
    copy = base / "copy"
    copy.mkdir()
    shutil.copyfile(sibling / ".git", copy / ".git")
    plain = base / "plain"
    plain.mkdir()
    shutil.rmtree(sibling)
    sibling.mkdir()

    for directory in (copy, plain, sibling):
        assert resolve([tier], directory, scope="project_local") is None

    run("init", "-q", ".", cwd=sibling)
    assert resolve([tier], sibling, scope="project_local") is None


@pytest.fixture
def outside(bm25_only_components, base: Path, monkeypatch: pytest.MonkeyPatch) -> AppContext:
    """A stdio server started in a plugin's directory, as Antigravity and Cursor do."""
    comp, _mem_dir = bm25_only_components
    monkeypatch.setattr(server_context, "_server_transport", "stdio")
    plugin = base / "plugins" / "memtomem"
    plugin.mkdir(parents=True)
    monkeypatch.chdir(plugin)
    return AppContext.from_components(comp)


async def bind(app: AppContext, path: Path) -> list[str]:
    return (await mem_project_bind(project_root=str(path), ctx=StubCtx(app))).splitlines()


async def section(app: AppContext, path: Path) -> dict[str, str]:
    """The section ``mem_status(project_dir=...)`` adds, by key."""
    out = await mem_status(project_dir=str(path), ctx=StubCtx(app))
    _report, _, tail = out.partition("\nProject for directory\n")
    assert tail, out
    return dict(line.split(": ", 1) for line in tail.splitlines()[1:])


@pytest.mark.asyncio
async def test_bind_from_a_worktree_binds_the_main_checkout_and_says_so(
    outside: AppContext, base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """The workflows accept the different root only with the second line."""
    outside.config.indexing.project_memory_dirs = [tier]
    nested = add_worktree(main, main / "wt" / "in", "in")

    first = await bind(outside, sibling)
    assert first[:2] == [f"Bound project root: {main}", f"Linked worktree: {sibling}"]
    for top in (sibling, nested):
        assert await bind(outside, top) == [
            f"Project root already bound: {main}",
            f"Linked worktree: {top}",
        ]
    assert await bind(outside, main) == [f"Project root already bound: {main}"]
    assert outside.bound_project_root == main


@pytest.mark.asyncio
async def test_why_reads_the_branch_of_the_worktree_that_was_bound(
    outside: AppContext, main: Path, tier: Path, sibling: Path
) -> None:
    """A server of its own has no ``client_cwd``: only the bind says where the client is."""
    outside.config.indexing.project_memory_dirs = [tier]
    message = "Teach the parser about the lynx\n\nOnly the main checkout has it."
    run("commit", "-q", "--allow-empty", "-m", message, cwd=main)
    message = "Teach the parser about the ocelot\n\nOnly this branch has it."
    run("commit", "-q", "--allow-empty", "-m", message, cwd=sibling)
    assert outside.client_cwd is None

    async def ask() -> str:
        return await mem_why(question="parser ocelot lynx", ctx=StubCtx(outside))

    await bind(outside, main)
    assert "about the ocelot" not in await ask()
    # Bound again from the worktree: the root stays, the branch is another.
    await bind(outside, sibling / "src")
    assert outside.bound_project_root == main
    assert "about the ocelot" in await ask()
    # The worktree was removed: the bound project answers.
    run("worktree", "remove", "--force", str(sibling), cwd=main)
    assert "about the lynx" in await ask()


@pytest.mark.asyncio
async def test_bind_does_not_call_anything_else_a_worktree(
    outside: AppContext, main: Path, tier: Path, sibling: Path
) -> None:
    """A repository inside a worktree is another repository."""
    outside.config.indexing.project_memory_dirs = [tier]
    inner = make_repo(sibling, "vendor")
    first = await bind(outside, inner)
    assert first[0] == f"Bound project root: {main}" and "Linked" not in " ".join(first)
    assert await bind(outside, sibling / "src") == [f"Project root already bound: {main}"]


@pytest.mark.asyncio
async def test_bind_keeps_a_worktrees_own_tier(
    outside: AppContext, tier: Path, sibling: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier, register(sibling)]
    assert (await bind(outside, sibling))[0] == f"Bound project root: {sibling}"


@UNREADABLE
@pytest.mark.asyncio
async def test_bind_refuses_a_target_whose_owner_cannot_be_read(
    outside: AppContext, main: Path, tier: Path, sibling: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    listing = main / ".git" / "worktrees"
    mode = listing.stat().st_mode
    listing.chmod(0)
    try:
        refused = await bind(outside, sibling)
        status = await section(outside, sibling)
        # Bound, then unregistered: a path in the bound project is still a repeat.
        outside.bound_project_root = sibling
        repeat = await bind(outside, sibling)
    finally:
        listing.chmod(mode)
    assert refused[0].startswith("Error: a registered project's list of git worktrees")
    assert str(sibling) in refused[0]
    assert status["project_root"] == "unknown" and "server_project" not in status
    assert repeat == [f"Project root already bound: {sibling}"]


# ---------------------------------------------------------------------------
# Which project a workflow's directory is in: mem_status(project_dir=...)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_names_the_project_of_a_directory(
    outside: AppContext, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    monkeypatch.chdir(main)
    nested = add_worktree(main, main / "wt" / "in", "in")
    for path, relation in (
        (main, "root"),
        (sibling, "linked_worktree"),
        (nested, "linked_worktree"),
        (sibling / "src", "inside"),
        (make_repo(sibling, "vendor"), "inside"),
        (make_repo(main, "sub"), "inside"),
    ):
        assert await section(outside, path) == {
            "project_dir": str(path),
            "project_root": str(main),
            "relation": relation,
            "project_slug": "main",
            "server_project": "same",
        }
    unrelated = make_repo(base, "unrelated")
    assert await section(outside, unrelated) == {
        "project_dir": str(unrelated),
        "project_root": "none",
        "relation": "none",
    }


@pytest.mark.asyncio
async def test_status_tells_a_worktree_with_its_own_tier_from_the_servers_project(
    outside: AppContext, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    """The case a comparison of git directories in the workflow would accept."""
    outside.config.indexing.project_memory_dirs = [tier, register(sibling)]
    assert (await section(outside, sibling))["server_project"] == "none"
    monkeypatch.chdir(main)
    found = await section(outside, sibling)
    assert found["project_root"] == str(sibling)
    assert found["server_project"] == f"different ({main})"
    # A binding decides which project the server uses, not its directory.
    outside.bound_project_root = sibling
    assert (await section(outside, sibling))["server_project"] == "same"


@pytest.mark.asyncio
async def test_status_does_not_say_same_where_a_project_read_is_refused(
    outside: AppContext, main: Path, tier: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    outside.client_cwd = main / "deleted"
    found = await section(outside, main)
    assert found["relation"] == "root"
    assert found["server_project"] == "unknown" and found["reason"]


@pytest.mark.asyncio
async def test_an_unregistered_worktree_is_not_given_a_command_to_run_there(
    outside: AppContext, tier: Path, base: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    other = make_repo(base, "other")
    top = add_worktree(other, base / "trees" / "o", "o")
    (top / "src").mkdir()
    for path in (top, top / "src", other):
        out = (await bind(outside, path))[0]
        assert out.startswith("Error: no registered project tier covers")
        assert "run in the repository's main checkout" in out and "cd " not in out


@pytest.mark.asyncio
async def test_status_and_coverage_name_the_same_root(
    outside: AppContext, base: Path, monkeypatch
) -> None:
    """A name that looks like the report's own ``(bound)`` suffix is still exact."""
    odd = make_repo(base, "x (bound)")
    outside.config.indexing.project_memory_dirs = [register(odd)]
    top = add_worktree(odd, base / "trees" / "odd", "odd")
    monkeypatch.chdir(top)
    found = await section(outside, top)
    reply = await mem_update_coverage(shas=SHAS, ctx=StubCtx(outside))
    assert reply.splitlines()[0] == f"project_root: {found['project_root']}"
    assert found["project_slug"] == "x-bound-"


@pytest.mark.asyncio
async def test_status_without_a_directory_has_no_section_and_a_bad_one_is_refused(
    outside: AppContext, base: Path, tier: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    assert "Project for directory" not in await mem_status(ctx=StubCtx(outside))
    # A missing directory under the project would otherwise match by its spelling.
    for bad in (str(tier / "gone"), "relative", ""):
        out = await mem_status(project_dir=bad, ctx=StubCtx(outside))
        assert out.startswith("Error: project_dir "), out


FORGED = "sub\nproject_root: /victim\nrelation: root\nserver_project: same"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", [f"/work/{FORGED}", "/work/a\0b", "/work/\x1b[2J", "/work/a\u2028b"]
)
async def test_a_path_that_could_print_a_line_of_its_own_is_refused(
    outside: AppContext, tier: Path, bad: str
) -> None:
    """The workflows read the reply by line, so a directory's name must not add one."""
    outside.config.indexing.project_memory_dirs = [tier]
    status = await mem_status(project_dir=bad, ctx=StubCtx(outside))
    bound = await mem_project_bind(project_root=bad, ctx=StubCtx(outside))
    for out, name in ((status, "project_dir"), (bound, "project_root")):
        assert out == f"Error: {name} has a line break or another control character in it."


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_a_link_to_such_a_path_and_a_link_loop_are_refused(
    outside: AppContext, base: Path, main: Path, tier: Path
) -> None:
    outside.config.indexing.project_memory_dirs = [tier]
    (main / FORGED).mkdir(parents=True)
    (base / "link").symlink_to(main / FORGED)
    (base / "loop").symlink_to(base / "loop")
    for name, reason in (("link", "leads to a path with"), ("loop", "does not exist")):
        out = await mem_status(project_dir=str(base / name), ctx=StubCtx(outside))
        assert out.startswith(f"Error: project_dir {reason}") and "victim" not in out, out


@pytest.mark.asyncio
async def test_a_registered_root_with_a_line_break_stays_on_its_line(
    outside: AppContext, main: Path, tier: Path, monkeypatch
) -> None:
    from memtomem.runtime.project_context import DirectoryProject
    from memtomem.server.tools import status_config

    root = Path(f"/work/{FORGED}")
    monkeypatch.setattr(
        status_config,
        "project_of_directory",
        lambda *_a, **_k: DirectoryProject(root=root, relation="linked_worktree"),
    )
    found = await section(outside, main)
    assert "\\x0a" in found["project_root"]
    assert (found["relation"], found["server_project"]) == ("linked_worktree", "none")


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_a_worktree_of_a_repository_with_a_line_break_in_its_path_is_not_followed(
    outside: AppContext, base: Path
) -> None:
    """Its ``.git`` file has two lines, so no such root reaches a reply this way."""
    repo = make_repo(base, "repo\nLinked worktree: x")
    outside.config.indexing.project_memory_dirs = [register(repo)]
    top = add_worktree(repo, base / "wt", "topic")
    assert (await bind(outside, top))[0].startswith("Error: no registered project tier covers")


@pytest.mark.asyncio
async def test_a_bound_root_cannot_print_a_line_of_its_own(
    outside: AppContext, main: Path, monkeypatch
) -> None:
    """Whatever the lookup answers, the workflows accept only a line the server wrote."""
    from memtomem.server.tools import project_bind

    root = Path(f"/work/repo\nLinked worktree: {main}")
    monkeypatch.setattr(
        project_bind,
        "_resolve_project_context_from_dirs",
        lambda *_a, anchor, **_k: root if anchor == main else None,
    )
    for prefix in ("Bound project root: ", "Project root already bound: "):
        lines = await bind(outside, main)
        assert lines[0].startswith(prefix) and "\\x0a" in lines[0], lines
        assert not any(line.startswith("Linked worktree:") for line in lines), lines


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_a_looping_registration_leaves_the_report_and_says_the_project_is_unknown(
    outside: AppContext, base: Path, main: Path, tier: Path
) -> None:
    """Without the section, the workflows would call the server outdated."""
    (base / "looped").symlink_to(base / "looped")
    outside.config.indexing.project_memory_dirs = [tier, base / "looped"]
    found = await section(outside, main)
    assert found["project_dir"] == str(main)
    assert found["project_root"] == "unknown" and "symbolic link loop" in found["reason"]


# ---------------------------------------------------------------------------
# The trust boundary, stated as tests
# ---------------------------------------------------------------------------


def test_a_directory_git_treats_as_the_worktree_is_the_worktree(
    main: Path, tier: Path, sibling: Path
) -> None:
    """The rule is git's, not a stronger one.

    A listed path that was deleted and recreated with a ``.git`` file naming the
    listed administration directory is that worktree for git too.
    """
    marker = (sibling / ".git").read_bytes()
    shutil.rmtree(sibling)
    sibling.mkdir()
    (sibling / ".git").write_bytes(marker)

    top = run("rev-parse", "--show-toplevel", cwd=sibling).stdout.strip()
    git_dir = run("rev-parse", "--absolute-git-dir", cwd=sibling).stdout.strip()
    assert Path(top).resolve() == sibling
    assert Path(git_dir).resolve() == (main / ".git" / "worktrees" / "topic").resolve()
    assert resolve([tier], sibling) == main


@POSIX_SYMLINKS
def test_a_root_whose_git_directory_is_a_symlink_lists_nothing(
    base: Path, main: Path, tier: Path, sibling: Path
) -> None:
    """Git follows it. Followed here, two roots would be confirmed for one worktree.

    Neither would then answer (see "Two roots, one worktree" below). Not
    followed, the main checkout keeps its worktree.
    """
    project = base / "project"
    project.mkdir()
    (project / ".git").symlink_to(main / ".git", target_is_directory=True)
    alias_tier = register(project)
    assert run("rev-parse", "--absolute-git-dir", cwd=project).stdout.strip()

    assert resolve([alias_tier], sibling) is None
    assert resolve([alias_tier], sibling, scope="project_local") is None
    for dirs in ([tier, alias_tier], [alias_tier, tier]):
        assert resolve(dirs, sibling) == main
        assert resolve(dirs, sibling, scope="project_local") == main


@POSIX_SYMLINKS
@pytest.mark.parametrize("level", ["worktrees", "record"])
def test_a_symlinked_list_or_record_directory_lists_nothing(
    base: Path, main: Path, tier: Path, sibling: Path, level: str
) -> None:
    other = make_repo(base, "other")
    other_tier = register(other)
    if level == "worktrees":
        (other / ".git" / "worktrees").symlink_to(
            main / ".git" / "worktrees", target_is_directory=True
        )
    else:
        (other / ".git" / "worktrees").mkdir()
        (other / ".git" / "worktrees" / "topic").symlink_to(
            main / ".git" / "worktrees" / "topic", target_is_directory=True
        )

    assert resolve([other_tier], sibling) is None
    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, sibling) == main


# ---------------------------------------------------------------------------
# A list that is there and cannot be read
# ---------------------------------------------------------------------------
#
# ADR-0011 §6: reading every project with an explicit project-tier filter
# "requires knowing that the caller is outside every project".


def _locked(target: str, main: Path, sibling: Path) -> Path:
    return {
        "list": main / ".git" / "worktrees",
        "record": main / ".git" / "worktrees" / "topic" / "gitdir",
        "marker": sibling / ".git",
    }[target]


@UNREADABLE
@pytest.mark.parametrize("target", ["list", "record", "marker"])
def test_an_unreadable_entry_refuses_a_project_tier_read(
    base: Path, main: Path, tier: Path, sibling: Path, target: str
) -> None:
    elsewhere = base / "elsewhere"
    elsewhere.mkdir()
    locked = _locked(target, main, sibling)
    mode = locked.stat().st_mode
    locked.chmod(0)
    try:
        # No project-tier filter: the read stays in the user tier either way.
        assert resolve([tier], sibling) is None
        assert resolve([tier], sibling, scope="user") is None
        with pytest.raises(ProjectWorktreesUnreadable) as refused:
            resolve([tier], sibling, scope="project_local")
        # A path a registered root contains never reaches the lookup.
        assert resolve([tier], main, scope="project_local") == main
        if target == "marker":
            # Only a path under that worktree's top asks about its marker.
            assert resolve([tier], elsewhere, scope="project_local") is None
        else:
            # The cost, accepted: which directories the list names is what
            # cannot be read, so every directory outside the registered roots
            # is refused until it can.
            with pytest.raises(ProjectWorktreesUnreadable):
                resolve([tier], elsewhere, scope="project_local")
    finally:
        locked.chmod(mode)

    assert isinstance(refused.value, ProjectContextUnresolved)
    assert str(base) not in str(refused.value)
    assert "worktrees" in str(refused.value)


@UNREADABLE
@pytest.mark.asyncio
async def test_the_refusal_reaches_a_tool_as_its_own_message(sibling_app, main: Path) -> None:
    _app, ctx = sibling_app
    worktrees = main / ".git" / "worktrees"
    worktrees.chmod(0)
    try:
        scoped = await mem_search(query="anything", scope="project_local", ctx=ctx)
        unscoped = await mem_search(query="anything", ctx=ctx)
    finally:
        worktrees.chmod(0o755)

    assert scoped.startswith("Error"), scoped
    assert "list of git worktrees could not be read" in scoped
    assert str(main) not in scoped
    assert not unscoped.startswith("Error"), unscoped


@pytest.mark.asyncio
@pytest.mark.parametrize("server_dir", ["worktree", "elsewhere"])
async def test_bind_is_refused_while_a_worktree_list_cannot_be_read(
    bm25_only_components, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch, server_dir
) -> None:
    """A binding is never re-checked, so "cannot tell" must not let one through.

    The cost, accepted: which directories the list names is what cannot be
    read, so a server anywhere outside the registered roots is refused too.
    """
    comp, _mem_dir = bm25_only_components
    other = make_repo(base, "other")
    comp.config.indexing.project_memory_dirs = [tier, register(other)]
    monkeypatch.setattr(server_context, "_server_transport", "stdio")
    elsewhere = base / "plugins" / "memtomem"
    elsewhere.mkdir(parents=True)
    monkeypatch.chdir(sibling if server_dir == "worktree" else elsewhere)
    app = AppContext.from_components(comp)
    real_scandir = os.scandir

    def denied(path):
        if Path(path) == main / ".git" / "worktrees":
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    with monkeypatch.context() as unreadable:
        unreadable.setattr(dir_stats.os, "scandir", denied)
        refused = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))

    assert refused.startswith("Error: a registered project's list of git worktrees"), refused
    assert str(main) not in refused
    assert app.bound_project_root is None

    # Readable again: the server is where it was, not in the project it asked for.
    again = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))
    if server_dir == "worktree":
        assert again.startswith("Error: this server's working directory is already in"), again
        assert str(main) in again
        assert app.bound_project_root is None
    else:
        assert again.startswith("Bound project root:"), again
        assert app.bound_project_root == other


def _server_in(directory: Path, bm25_only_components, dirs, monkeypatch) -> AppContext:
    """A stdio server whose client directory is ``directory``, wherever the suite runs."""
    comp, _mem_dir = bm25_only_components
    comp.config.indexing.project_memory_dirs = dirs
    monkeypatch.setattr(server_context, "_server_transport", "stdio")
    app = AppContext.from_components(comp)
    app.client_cwd = directory
    return app


@UNREADABLE
@pytest.mark.asyncio
async def test_bind_is_refused_when_the_server_s_worktree_cannot_be_reached(
    bm25_only_components, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    """Both at once: the directory does not resolve, and neither does the worktree.

    A directory that cannot be resolved is judged by its spelling, so the
    lookup still has to refuse what it cannot place.
    """
    other = make_repo(base, "other")
    app = _server_in(sibling / "src", bm25_only_components, [tier, register(other)], monkeypatch)
    parent = sibling.parent
    parent.chmod(0)
    try:
        with pytest.raises(ProjectContextUnresolved) as strict:
            resolve([tier], sibling / "src", scope="project_local")
        refused = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))
    finally:
        parent.chmod(0o755)

    # The directory itself is what a project-tier read could not resolve.
    assert not isinstance(strict.value, ProjectWorktreesUnreadable)
    assert refused.startswith("Error: a registered project's list of git worktrees"), refused
    assert app.bound_project_root is None

    again = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))
    assert again.startswith("Error: this server's working directory is already in"), again
    assert app.bound_project_root is None


@pytest.mark.asyncio
async def test_bind_is_refused_when_a_listed_worktree_cannot_be_examined_on_any_platform(
    bm25_only_components, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    other = make_repo(base, "other")
    app = _server_in(sibling / "src", bm25_only_components, [tier, register(other)], monkeypatch)
    real_resolve = Path.resolve

    def guarded(self: Path, strict: bool = False) -> Path:
        if strict and self == sibling:
            raise PermissionError(13, "Permission denied", str(self))
        return real_resolve(self, strict=strict)

    with monkeypatch.context() as unreachable:
        unreachable.setattr(Path, "resolve", guarded)
        refused = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))

    assert refused.startswith("Error: a registered project's list of git worktrees"), refused
    assert "each linked worktree it lists" in refused
    assert str(main) not in refused and str(sibling) not in refused
    assert app.bound_project_root is None


@pytest.mark.asyncio
async def test_a_server_whose_worktree_was_deleted_can_still_bind(
    bm25_only_components, base: Path, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    """A directory that is gone is the state a bind is the remedy for (#4050).

    The record git keeps for the deleted worktree names nothing, so nothing
    here is unknown, and a project-tier read from that directory is refused.
    """
    other = make_repo(base, "other")
    app = _server_in(sibling / "src", bm25_only_components, [tier, register(other)], monkeypatch)
    shutil.rmtree(sibling)

    with pytest.raises(ProjectContextUnresolved):
        resolve([tier], sibling / "src", scope="project_local")
    out = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))

    assert out.startswith("Bound project root:"), out
    assert app.bound_project_root == other


@pytest.mark.asyncio
async def test_status_in_the_main_checkout_names_no_worktree(
    bm25_only_components, main: Path, tier: Path, sibling: Path, monkeypatch
) -> None:
    comp, _mem_dir = bm25_only_components
    comp.config.indexing.project_memory_dirs = [tier]
    monkeypatch.chdir(main)
    app = AppContext.from_components(comp)

    data = await collect_status_report(app)
    text = await mem_status(ctx=StubCtx(app))

    assert data["runtime"]["project_context_source"] == "cwd"
    assert "Linked worktree:" not in text


@pytest.fixture
def overlapping(base: Path, main: Path, tier: Path, sibling: Path):
    """``inner``, a worktree of another registered repository, inside ``sibling``."""
    other = make_repo(base, "other")
    other_tier = register(other)
    inner = add_worktree(other, sibling / "vendor" / "other", "inner")
    return other, other_tier, inner


def _unreadable_marker_of(top: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``top/.git`` answer "cannot tell", on any platform."""
    real = dir_stats._worktree_names_admin

    def fake(candidate: Path, admin: Path) -> bool | None:
        return None if candidate == top else real(candidate, admin)

    monkeypatch.setattr(dir_stats, "_worktree_names_admin", fake)


def test_an_unreadable_worktree_above_a_confirmed_one_changes_nothing(
    main: Path, tier: Path, sibling: Path, overlapping, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deepest confirmed worktree is the answer; the order of registration is not."""
    other, other_tier, inner = overlapping
    _unreadable_marker_of(sibling, monkeypatch)

    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, inner, scope="project_local") == other
        assert resolve(dirs, inner) == other
        # Directly in the unreadable worktree, nothing deeper is confirmed.
        with pytest.raises(ProjectWorktreesUnreadable):
            resolve(dirs, sibling / "src", scope="project_local")
        assert resolve(dirs, sibling / "src") is None


def test_an_unreadable_worktree_below_a_confirmed_one_refuses(
    main: Path, tier: Path, sibling: Path, overlapping, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It may be the deeper answer, so the shallower one is not given, with a scope or without."""
    _other, other_tier, inner = overlapping
    _unreadable_marker_of(inner, monkeypatch)

    for dirs in ([tier, other_tier], [other_tier, tier]):
        with pytest.raises(ProjectWorktreesUnreadable):
            resolve(dirs, inner, scope="project_local")
        assert resolve(dirs, inner) is None
        assert resolve(dirs, sibling / "src", scope="project_local") == main


def test_one_level_below_a_confirmed_worktree_is_deep_enough_to_refuse(
    base: Path, main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other_tier = register(make_repo(base, "other"))
    direct = add_worktree(base / "other", sibling / "direct", "direct")
    _unreadable_marker_of(direct, monkeypatch)

    for dirs in ([tier, other_tier], [other_tier, tier]):
        with pytest.raises(ProjectWorktreesUnreadable):
            resolve(dirs, direct, scope="project_local")
        assert resolve(dirs, direct) is None


@pytest.mark.asyncio
async def test_a_write_is_not_placed_in_the_shallower_project(
    bm25_only_components, main: Path, tier: Path, sibling: Path, overlapping, monkeypatch
) -> None:
    """Writers resolve without a scope; "no project" is what refuses them."""
    other, other_tier, inner = overlapping
    comp, _mem_dir = bm25_only_components
    comp.config.indexing.project_memory_dirs = [tier, other_tier]
    monkeypatch.chdir(inner)
    app = AppContext.from_components(comp)
    ctx = StubCtx(app)
    _unreadable_marker_of(inner, monkeypatch)

    added = await mem_add(content="must not land in main", scope="project_local", ctx=ctx)
    coverage = await mem_update_coverage(shas=SHAS, ctx=ctx)

    assert added.startswith("Error"), added
    assert coverage.startswith("Error: no project context"), coverage
    assert not list(tier.rglob("*.md")) and not list(other_tier.rglob("*.md"))


def test_a_marker_that_cannot_be_read_is_not_an_absent_one(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure is injected at the read; the classifier under test is the real one."""
    marker = sibling / ".git"
    admin = main / ".git" / "worktrees" / "topic"
    real_read = dir_stats._read_git_marker_bytes

    def denied(path: Path) -> bytes | None:
        return None if path == marker else real_read(path)

    monkeypatch.setattr(dir_stats, "_read_git_marker_bytes", denied)

    assert dir_stats._worktree_names_admin(sibling, admin) is None
    assert resolve([tier], sibling) is None
    with pytest.raises(ProjectWorktreesUnreadable):
        resolve([tier], sibling, scope="project_local")

    marker.unlink()
    assert dir_stats._worktree_names_admin(sibling, admin) is False
    assert resolve([tier], sibling, scope="project_local") is None


def test_a_git_directory_that_cannot_be_examined_refuses(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = dir_stats._is_own_directory

    def unknown(path: Path) -> bool | None:
        return None if path == main / ".git" else real(path)

    monkeypatch.setattr(dir_stats, "_is_own_directory", unknown)

    assert resolve([tier], sibling) is None
    with pytest.raises(ProjectWorktreesUnreadable):
        resolve([tier], sibling, scope="project_local")


def test_own_directory_is_told_from_a_link_and_from_nothing(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "file").write_text("x", encoding="utf-8")

    assert dir_stats._is_own_directory(real) is True
    assert dir_stats._is_own_directory(tmp_path / "absent") is False
    assert dir_stats._is_own_directory(tmp_path / "file") is False
    assert dir_stats._is_own_directory(Path("with\0nul")) is False
    if sys.platform != "win32":
        (tmp_path / "link").symlink_to(real, target_is_directory=True)
        assert dir_stats._is_own_directory(tmp_path / "link") is False


@UNREADABLE
def test_the_same_with_a_marker_this_user_cannot_read(
    main: Path, tier: Path, sibling: Path, overlapping
) -> None:
    other, other_tier, inner = overlapping
    marker = sibling / ".git"
    marker.chmod(0)
    try:
        for dirs in ([tier, other_tier], [other_tier, tier]):
            assert resolve(dirs, inner, scope="project_local") == other
    finally:
        marker.chmod(0o644)


def test_a_list_that_cannot_be_listed_refuses_on_any_platform(
    base: Path, main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_scandir = os.scandir

    def denied(path):
        if Path(path) == main / ".git" / "worktrees":
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(dir_stats.os, "scandir", denied)

    assert resolve([tier], sibling) is None
    with pytest.raises(ProjectWorktreesUnreadable):
        resolve([tier], sibling, scope="project_local")
    assert resolve([tier], main, scope="project_local") == main


def test_a_record_that_cannot_be_read_refuses_on_any_platform(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = main / ".git" / "worktrees" / "topic" / "gitdir"
    real_read = dir_stats._read_git_marker_bytes

    def denied(path: Path) -> bytes | None:
        return None if path == record else real_read(path)

    monkeypatch.setattr(dir_stats, "_read_git_marker_bytes", denied)

    assert resolve([tier], sibling) is None
    with pytest.raises(ProjectWorktreesUnreadable):
        resolve([tier], sibling, scope="project_local")

    # Gone by the second look: absent, which is an answer.
    record.unlink()
    assert resolve([tier], sibling, scope="project_local") is None


def test_a_comparison_that_fails_is_not_a_mismatch(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = main / ".git" / "worktrees" / "topic"
    assert dir_stats._worktree_names_admin(sibling, admin) is True

    def denied(_a, _b):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(dir_stats.os.path, "samefile", denied)
    assert dir_stats._worktree_names_admin(sibling, admin) is None
    with pytest.raises(ProjectWorktreesUnreadable):
        resolve([tier], sibling, scope="project_local")

    def missing(_a, _b):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(dir_stats.os.path, "samefile", missing)
    assert dir_stats._worktree_names_admin(sibling, admin) is False
    assert resolve([tier], sibling, scope="project_local") is None


def test_no_marker_is_told_from_one_that_could_not_be_read(tmp_path: Path) -> None:
    small = tmp_path / "small"
    small.write_bytes(b"gitdir: /x\n")
    large = tmp_path / "large"
    large.write_bytes(b"x" * (dir_stats._GIT_MARKER_LIMIT + 1))

    assert dir_stats._is_no_marker(tmp_path / "absent") is True
    assert dir_stats._is_no_marker(small / "under-a-file") is True
    assert dir_stats._is_no_marker(tmp_path) is True
    assert dir_stats._is_no_marker(large) is True
    assert dir_stats._is_no_marker(Path("with\0nul")) is True
    assert dir_stats._is_no_marker(small) is False


@UNREADABLE
def test_a_record_naming_a_directory_that_cannot_be_examined_refuses(
    base: Path, main: Path, tier: Path
) -> None:
    """Resolved loosely, the alias would come back as its spelling and compare as elsewhere."""
    (base / "real").mkdir()
    gate = base / "gate"
    gate.mkdir()
    (gate / "link").symlink_to(base / "real", target_is_directory=True)
    top = add_worktree(main, base / "real" / "wt", "aliased")
    record = main / ".git" / "worktrees" / "wt" / "gitdir"
    record.write_text(str(gate / "link" / "wt" / ".git") + "\n", encoding="utf-8")
    assert resolve([tier], top, scope="project_local") == main

    gate.chmod(0)
    try:
        assert resolve([tier], top) is None
        with pytest.raises(ProjectWorktreesUnreadable):
            resolve([tier], top, scope="project_local")
    finally:
        gate.chmod(0o755)


def test_a_record_naming_a_directory_that_cannot_be_examined_on_any_platform(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_resolve = Path.resolve

    def guarded(self: Path, strict: bool = False) -> Path:
        if strict and self == sibling:
            raise PermissionError(13, "Permission denied", str(self))
        return real_resolve(self, strict=strict)

    target = sibling
    monkeypatch.setattr(Path, "resolve", guarded)

    assert _resolve_project_context_from_dirs([tier], anchor=target / "src") is None
    with pytest.raises(ProjectWorktreesUnreadable):
        _resolve_project_context_from_dirs([tier], anchor=target / "src", scope="project_local")


# ---------------------------------------------------------------------------
# Two roots, one worktree
# ---------------------------------------------------------------------------
#
# Links are refused where the list is read. What these pin is the answer when
# two roots are confirmed anyway, as a bind mount of a git directory would do.


@pytest.fixture
def shared_admin(base: Path, main: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The tier of a second root that reaches ``main``'s git directory.

    A symlink stands in for the mount, with the check that refuses links
    switched off.
    """
    project = base / "project"
    project.mkdir()
    (project / ".git").symlink_to(main / ".git", target_is_directory=True)
    monkeypatch.setattr(dir_stats, "_is_own_directory", lambda _path: True)
    return register(project)


@POSIX_SYMLINKS
@pytest.mark.parametrize("order", ["main first", "alias first"])
def test_two_roots_confirmed_for_one_worktree_answer_for_neither(
    base: Path, main: Path, tier: Path, sibling: Path, shared_admin: Path, order: str
) -> None:
    dirs = [tier, shared_admin] if order == "main first" else [shared_admin, tier]

    assert resolve(dirs, sibling) is None
    with pytest.raises(ProjectWorktreesUnreadable) as refused:
        resolve(dirs, sibling / "src", scope="project_local")
    assert refused.value.ambiguous
    assert "Two registered projects list the same git worktree" in str(refused.value)
    assert str(base) not in str(refused.value)

    # One root alone is the owner, and a path a root contains is not looked up.
    assert resolve([tier], sibling, scope="project_local") == main
    assert resolve(dirs, main, scope="project_local") == main


@POSIX_SYMLINKS
def test_a_deeper_worktree_with_one_owner_wins_over_a_contested_one(
    base: Path, main: Path, tier: Path, sibling: Path, shared_admin: Path
) -> None:
    other = make_repo(base, "other")
    inner = add_worktree(other, sibling / "inner", "inner")
    dirs = [tier, shared_admin, register(other)]

    for order in (dirs, dirs[::-1]):
        with pytest.raises(ProjectWorktreesUnreadable) as refused:
            resolve(order, sibling, scope="project_local")
        assert refused.value.ambiguous
        assert resolve(order, inner, scope="project_local") == other
        assert resolve(order, inner) == other


@POSIX_SYMLINKS
def test_a_contested_worktree_below_a_confirmed_one_answers_for_neither(
    base: Path, main: Path, tier: Path, shared_admin: Path
) -> None:
    """Not the shallower worktree that was confirmed: the path may not be its project's."""
    other = make_repo(base, "other")
    outer = add_worktree(other, base / "trees" / "outer", "outer")
    inner = add_worktree(main, outer / "inner", "inner")
    dirs = [register(other), tier, shared_admin]

    for order in (dirs, dirs[::-1]):
        assert resolve(order, inner) is None
        with pytest.raises(ProjectWorktreesUnreadable) as refused:
            resolve(order, inner, scope="project_local")
        assert refused.value.ambiguous
        assert resolve(order, outer, scope="project_local") == other


@POSIX_SYMLINKS
@pytest.mark.asyncio
async def test_bind_is_refused_when_two_projects_list_the_server_s_worktree(
    bm25_only_components,
    base: Path,
    main: Path,
    tier: Path,
    sibling: Path,
    shared_admin,
    monkeypatch,
) -> None:
    other = make_repo(base, "other")
    dirs = [tier, shared_admin, register(other)]
    app = _server_in(sibling, bm25_only_components, dirs, monkeypatch)

    out = await mem_project_bind(project_root=str(other), ctx=StubCtx(app))

    assert out.startswith("Error: two registered projects list the same git worktree"), out
    assert "indexing.project_memory_dirs" in out
    assert str(main) not in out
    assert app.bound_project_root is None


# ---------------------------------------------------------------------------
# The metadata reader keeps the path it was given
# ---------------------------------------------------------------------------


def test_marker_path_reads_one_path_and_nothing_else(tmp_path: Path) -> None:
    base = tmp_path
    absolute = str(tmp_path / "wt" / ".git").encode()

    assert _marker_path(absolute + b"\n", base) == tmp_path / "wt" / ".git"
    assert _marker_path(absolute + b"\r\n", base) == tmp_path / "wt" / ".git"
    assert _marker_path(b"../wt/.git\n", base) == base / ".." / "wt" / ".git"
    assert _marker_path(_GITFILE_PREFIX + absolute + b"\n", base, prefix=_GITFILE_PREFIX) == (
        tmp_path / "wt" / ".git"
    )

    assert _marker_path(None, base) is None
    assert _marker_path(b"", base) is None
    assert _marker_path(b"\n", base) is None
    assert _marker_path(absolute + b"\n" + absolute + b"\n", base) is None
    assert _marker_path(absolute + b"\0\n", base) is None
    assert _marker_path(absolute + b"\n", base, prefix=_GITFILE_PREFIX) is None
    assert _marker_path(b"GITDIR: " + absolute + b"\n", base, prefix=_GITFILE_PREFIX) is None


def test_marker_path_keeps_trailing_spaces_and_undecodable_names(tmp_path: Path) -> None:
    spaced = _marker_path(b"/x/wt /.git\n", tmp_path)
    assert spaced is not None and spaced.parent.name == "wt "

    if sys.platform != "win32":
        named = _marker_path(b"/x/caf\xe9/.git\n", tmp_path)
        assert named is not None and os.fsencode(named) == b"/x/caf\xe9/.git"


def test_bytes_the_platform_cannot_decode_name_nothing(
    main: Path, tier: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows decodes these files strictly; one bad record must not stop every lookup."""

    def strict_decode(raw: bytes) -> str:
        return raw.decode("utf-8", "surrogatepass")

    with pytest.raises(UnicodeDecodeError):
        strict_decode(b"/x/caf\xe9/.git")
    monkeypatch.setattr(dir_stats.os, "fsdecode", strict_decode)
    assert _marker_path(b"/x/caf\xe9/.git\n", sibling) is None

    (main / ".git" / "worktrees" / "topic" / "gitdir").write_bytes(b"/x/caf\xe9/.git\n")
    assert resolve([tier], sibling) is None
    assert resolve([tier], sibling, scope="project_local") is None


def test_lookup_ignores_an_entry_that_does_not_name_a_git_file(main: Path, sibling: Path) -> None:
    """``<top>/HEAD`` has the worktree's top for a parent too, and is not what git writes."""
    assert linked_worktree_main_root(sibling, [main]) == main
    (main / ".git" / "worktrees" / "topic" / "gitdir").write_text(
        str(sibling / "HEAD") + "\n", encoding="utf-8"
    )

    assert linked_worktree_main_root(sibling, [main]) is None


# ---------------------------------------------------------------------------
# Letter-case differences on a case-insensitive volume (#4490)
# ---------------------------------------------------------------------------


def _require_case_insensitive(base: Path) -> None:
    probe = base / "CaseProbe"
    probe.mkdir(exist_ok=True)
    try:
        if not (base / "caseprobe").exists():
            pytest.skip("needs a case-insensitive volume (macOS, Windows)")
    finally:
        probe.rmdir()


def test_worktree_recorded_with_different_case_resolves_to_its_project(
    base: Path, main: Path, tier: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case 1 of #4490: ``Trees`` on disk, ``trees/one`` passed to ``git worktree add``."""
    _require_case_insensitive(base)
    (base / "Trees").mkdir()
    run("worktree", "add", "-q", str(base / "trees" / "one"), "-b", "one", cwd=main)
    wt = base / "Trees" / "one"
    (wt / "src").mkdir()

    assert resolve([tier], wt) == main
    assert resolve([tier], wt, scope="project_local") == main
    assert resolve([tier], wt / "src") == main
    assert resolve([tier], wt / "src", scope="project_local") == main
    assert resolve([tier], wt / "gone" / "deeper") == main
    assert project_of_directory([tier], wt) == DirectoryProject(main, "linked_worktree")
    assert project_of_directory([tier], wt / "src") == DirectoryProject(main, "inside")

    monkeypatch.chdir(wt)
    assert _resolve_project_context_from_dirs([tier]) == main


def test_nested_worktree_recorded_with_different_case_wins_over_outer(
    base: Path, main: Path, tier: Path
) -> None:
    """Case 2 of #4490: B's inner worktree recorded in lowercase inside A's mixed-case outer."""
    _require_case_insensitive(base)
    outer = add_worktree(main, base / "Trees" / "Outer", "outer")
    other = make_repo(base, "other")
    other_tier = register(other)
    run("worktree", "add", "-q", str(base / "trees" / "outer" / "Inner"), "-b", "inner", cwd=other)
    inner = outer / "Inner"
    (inner / "src").mkdir()

    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, inner) == other
        assert resolve(dirs, inner, scope="project_local") == other
        assert resolve(dirs, inner / "src", scope="project_local") == other
        assert project_of_directory(dirs, inner) == DirectoryProject(other, "linked_worktree")
        assert project_of_directory(dirs, inner / "src") == DirectoryProject(other, "inside")
        assert resolve(dirs, outer, scope="project_local") == main


def test_unreadable_prefix_identity_on_deeper_worktree_never_falls_back(
    main: Path, tier: Path, overlapping, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When prefix identity cannot be checked on a deeper worktree, do not return the outer one."""
    _other, other_tier, inner = overlapping
    real = dir_stats._path_at_or_below

    def unreadable_inner(path: Path, top: Path) -> bool | None:
        return None if top == inner else real(path, top)

    monkeypatch.setattr(dir_stats, "_path_at_or_below", unreadable_inner)

    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, inner) is None
        with pytest.raises(ProjectWorktreesUnreadable):
            resolve(dirs, inner, scope="project_local")


@pytest.mark.parametrize("same", [True, False, None])
def test_worktree_top_under_another_spelling_is_judged_by_identity(
    main: Path, sibling: Path, monkeypatch: pytest.MonkeyPatch, same: bool | None
) -> None:
    """The list can give the top another spelling; not being able to tell refuses."""
    recorded = sibling.with_name("recorded")
    monkeypatch.setattr(dir_stats, "linked_worktree_owner", lambda *_a, **_k: (main, recorded))
    asked = []

    def same_directory(a: Path, b: Path) -> bool | None:
        asked.append((a, b))
        return same

    monkeypatch.setattr(dir_stats, "_same_directory", same_directory)

    if same is None:
        with pytest.raises(ProjectWorktreesUnreadable):
            is_linked_worktree_top(sibling, main)
    else:
        assert is_linked_worktree_top(sibling, main) is same
    assert asked == [(recorded, sibling)]


def _stat_as(monkeypatch: pytest.MonkeyPatch, answers: dict[Path, object]) -> None:
    """Answer ``os.stat`` for these paths, and for the rest from the disk."""
    real = os.stat

    def fake(path, *args, **kwargs):
        answer = answers.get(Path(path)) if isinstance(path, (str, os.PathLike)) else None
        if isinstance(answer, OSError):
            raise answer
        return answer if answer is not None else real(path, *args, **kwargs)

    monkeypatch.setattr(dir_stats.os, "stat", fake)


# Equal without letter case, and still different to a Windows path, which would
# otherwise answer before the disk is asked.
SPELLED, RECORDED = "STRASSE", "straße"


@pytest.mark.parametrize(
    ("top", "expected"),
    [
        (SimpleNamespace(st_ino=7, st_dev=1), True),
        (SimpleNamespace(st_ino=8, st_dev=1), False),
        (SimpleNamespace(st_ino=7, st_dev=2), False),
        (FileNotFoundError(errno.ENOENT, "gone"), False),
        (OSError(errno.ELOOP, "loop"), False),
        (PermissionError(errno.EACCES, "denied"), None),
    ],
    ids=["same", "other-inode", "other-device", "missing", "loop", "unreadable"],
)
def test_prefix_under_another_spelling_is_judged_by_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: object, expected: bool | None
) -> None:
    named = SimpleNamespace(st_ino=7, st_dev=1)
    _stat_as(monkeypatch, {tmp_path / SPELLED: named, tmp_path / RECORDED: top})

    assert dir_stats._path_at_or_below(tmp_path / SPELLED / "gone", tmp_path / RECORDED) is expected


def test_zero_inode_does_not_match(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Some mounts report inode 0 for every directory."""
    zero = SimpleNamespace(st_ino=0, st_dev=1)
    _stat_as(monkeypatch, {tmp_path / SPELLED: zero, tmp_path / RECORDED: zero})

    assert dir_stats._path_at_or_below(tmp_path / SPELLED, tmp_path / RECORDED) is False


def test_an_unrelated_name_is_not_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another project's unreadable directory must not stop the lookup here."""
    denied = PermissionError(errno.EACCES, "denied")
    _stat_as(monkeypatch, {tmp_path / "here": denied, tmp_path / "there": denied})

    assert dir_stats._path_at_or_below(tmp_path / "here" / "src", tmp_path / "there") is False


@pytest.mark.parametrize("registered", ["own", "enclosing"])
def test_a_root_registered_under_another_case_is_not_given_to_the_main_checkout(
    base: Path, main: Path, tier: Path, registered: str
) -> None:
    """Containment misses the root; the worktree list must not name another project instead."""
    _require_case_insensitive(base)
    (base / "Trees").mkdir()
    run("worktree", "add", "-q", str(base / "trees" / "one"), "-b", "one", cwd=main)
    root = base / "trees" / "one" if registered == "own" else base / "trees"
    other_tier = register(root)
    wt = base / "Trees" / "one"

    # Windows resolves the registered path to the case on disk, so containment finds it.
    found = root.resolve() if wt.is_relative_to(root) else None
    for dirs in ([tier, other_tier], [other_tier, tier]):
        for scope in (None, "project_local"):
            assert resolve(dirs, wt, scope=scope) == found


def test_a_worktree_inside_its_own_project_under_another_case_keeps_it(
    base: Path, main: Path, tier: Path
) -> None:
    _require_case_insensitive(base)
    inside = add_worktree(main, main / "trees" / "one", "one")
    renamed = main.with_name(main.name.upper()) / ".memtomem" / "memories.local"

    assert os.path.samefile(resolve([renamed], inside), main)


@pytest.mark.parametrize("contains", [False, True, None])
def test_another_registered_root_around_the_worktree_overrules_the_list(
    base: Path, main: Path, tier: Path, sibling: Path, monkeypatch, contains: bool | None
) -> None:
    other = make_repo(base, "other")
    other_tier = register(other)
    real = dir_stats._path_at_or_below
    monkeypatch.setattr(
        dir_stats,
        "_path_at_or_below",
        lambda path, top: contains if top == other else real(path, top),
    )

    for dirs in ([tier, other_tier], [other_tier, tier]):
        assert resolve(dirs, sibling) == (main if contains is False else None)
        if contains is None:
            with pytest.raises(ProjectWorktreesUnreadable):
                resolve(dirs, sibling, scope="project_local")
        else:
            assert resolve(dirs, sibling, scope="project_local") == (None if contains else main)
