"""#3631: an explicit ``file=`` is written only where it is spelled.

``mem_add`` and ``mem_batch_add`` resolve a caller's ``file=`` and used to accept
the result when it was under any configured root. A link on the spelled path
— at a project's tier entry, below a regular tier, at the leaf, in an
unregistered checkout, or in the user tier — carried the write into another
project's registered tier, indexed as that project's. The rule now is that the
path must already be the one it resolves to: no link, junction or ``..`` on
it. Where a link sits, or whose it is, is not judged.

Each refusal compares project B's whole ``.memtomem`` tree before and after
(a refused write takes no lock and makes no sidecar), and checks that the
answer names neither project's path. Nothing here imports the new helper
except its own unit tests at the bottom, so the refusal cases also run against
a revision without the fix and show each write reaching B.
"""

from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import SimpleNamespace

import pytest

from helpers import StubCtx
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud

REFUSAL = "must be spelled as the path it resolves to"
SEED = "## Earlier\n\nAn entry B wrote itself.\n"


def _snapshot(root: Path) -> dict[str, bytes | str]:
    out: dict[str, bytes | str] = {}
    for p in sorted(root.rglob("*")):
        key = p.relative_to(root).as_posix()
        if p.is_symlink():
            out[key] = "link->" + str(p.readlink())
        elif p.is_dir():
            out[key] = "dir"
        else:
            out[key] = p.read_bytes()
    return out


def _link(link: Path, target: Path) -> None:
    link.symlink_to(target, target_is_directory=target.is_dir())


@pytest.fixture
def projects(tmp_path):
    """Project B with both real, registered tiers; project A with a real shared tier.

    Each tier of B holds a seeded ``note.md``, so an append into it shows up in
    the snapshot as well as a new file.
    """
    a = tmp_path / "project-a"
    b = tmp_path / "project-b"
    for root in (a, b):
        (root / ".git").mkdir(parents=True)
    b_shared = b / ".memtomem" / "memories"
    b_local = b / ".memtomem" / "memories.local"
    for tier in (b_shared, b_local):
        tier.mkdir(parents=True)
        (tier / "note.md").write_text(SEED, encoding="utf-8")
    a_shared = a / ".memtomem" / "memories"
    a_shared.mkdir(parents=True)
    return SimpleNamespace(
        root=tmp_path,
        a=a,
        b=b,
        a_shared=a_shared,
        a_local=a / ".memtomem" / "memories.local",
        b_shared=b_shared,
        b_local=b_local,
        b_dot=b / ".memtomem",
    )


def _ctx(comp, monkeypatch, p, *extra: Path) -> StubCtx:
    """Project context A; B's tiers, A's shared tier and ``extra`` registered."""
    comp.config.indexing.project_memory_dirs = [p.b_shared, p.b_local, p.a_shared, *extra]
    monkeypatch.setattr(
        "memtomem.server.tools.search._resolve_project_context_root", lambda app: p.a
    )
    return StubCtx(AppContext.from_components(comp))


def _real_a_local(p) -> Path:
    p.a_local.mkdir(parents=True)
    return p.a_local


def _assert_refused(text: str, p, before, *, refusal: str | tuple[str, ...] = REFUSAL) -> None:
    """A tuple accepts any of its answers, for a case whose answer depends on the interpreter."""
    assert text.startswith("Error: "), text
    assert "nothing was written" in text, text
    answers = (refusal,) if isinstance(refusal, str) else refusal
    assert any(answer in text for answer in answers), text
    assert str(p.root) not in text, text
    assert p.root.as_posix() not in text, text
    assert _snapshot(p.b_dot) == before


async def _add(ctx, file: str, *, batch: bool = False, **kw) -> str:
    if batch:
        return await memory_crud.mem_batch_add(
            entries=[{"key": "k", "value": "a note written from project a"}],
            file=file,
            ctx=ctx,
            **kw,
        )
    return await memory_crud.mem_add(
        content="a note written from project a", file=file, ctx=ctx, **kw
    )


# ---------------------------------------------------------------------------
# The issue's three rows
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_absolute_file_through_a_linked_tier_is_refused(
    bm25_only_components, monkeypatch, projects, batch
):
    comp, _ = bm25_only_components
    _link(projects.a_local, projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(projects.a_local / "x.md"), batch=batch, scope="project_local")

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_relative_dotdot_into_a_linked_sibling_tier_is_refused(
    bm25_only_components, monkeypatch, projects
):
    comp, _ = bm25_only_components
    _link(projects.a_local, projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(
        ctx, "../memories.local/x.md", scope="project_shared", confirm_project_shared=True
    )

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_relative_file_through_a_link_below_a_regular_tier_is_refused(
    bm25_only_components, monkeypatch, projects, batch
):
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    _link(a_local / "sub", projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, "sub/x.md", batch=batch, scope="project_local")

    _assert_refused(out, projects, before)


# ---------------------------------------------------------------------------
# Other spellings that reach B through a link
# ---------------------------------------------------------------------------


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_link_in_an_unregistered_checkout_is_refused(
    bm25_only_components, monkeypatch, projects
):
    comp, _ = bm25_only_components
    c = projects.root / "project-c"
    c.mkdir()
    _link(c / "notes", projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(c / "notes" / "x.md"))

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["relative", "absolute"])
async def test_leaf_link_to_another_projects_note_is_refused(
    bm25_only_components, monkeypatch, projects, spelling
):
    """An existing ``note.md`` reached through a leaf link: the write would be an append."""
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    _link(a_local / "x.md", projects.b_local / "note.md")
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    before = _snapshot(projects.b_dot)

    file = "x.md" if spelling == "relative" else str(a_local / "x.md")
    out = await _add(ctx, file, scope="project_local")

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_alias_chained_through_a_link_inside_a_checkout_is_refused(
    bm25_only_components, monkeypatch, projects
):
    """``alias -> A/link -> B``: the outer link alone points at a project root's alias."""
    comp, _ = bm25_only_components
    _link(projects.a / "link", projects.b)
    _link(projects.root / "alias", projects.a / "link")
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(
        ctx,
        str(projects.root / "alias" / ".memtomem" / "memories.local" / "x.md"),
        scope="project_local",
    )

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_user_relative_file_through_a_link_into_a_project_tier_is_refused(
    bm25_only_components, monkeypatch, projects
):
    comp, mem_dir = bm25_only_components
    _link(mem_dir / "checkout-link", projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, "checkout-link/x.md")

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_link_to_a_case_variant_of_a_registered_tier_is_refused(
    bm25_only_components, monkeypatch, projects
):
    variant = projects.b_dot / "MEMORIES.LOCAL"
    if not variant.is_dir() or not (variant / "note.md").exists():
        pytest.skip("case-sensitive filesystem: the variant names no directory")
    comp, _ = bm25_only_components
    _link(projects.root / "variant-link", variant)
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(projects.root / "variant-link" / "note.md"))

    _assert_refused(out, projects, before)


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_alias_to_the_user_tier_is_refused(bm25_only_components, monkeypatch, projects):
    """A machine-level alias is refused too: the rule does not judge whose link it is."""
    comp, mem_dir = bm25_only_components
    _link(projects.root / "user-alias", mem_dir)
    ctx = _ctx(comp, monkeypatch, projects)
    before = sorted(p.name for p in mem_dir.iterdir())

    out = await _add(ctx, str(projects.root / "user-alias" / "x.md"))

    assert out.startswith("Error: "), out
    assert REFUSAL in out, out
    assert sorted(p.name for p in mem_dir.iterdir()) == before


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_symlink_loop_on_the_path_is_refused_without_its_path(
    bm25_only_components, monkeypatch, projects
):
    """3.12's ``resolve()`` raises on a loop; 3.13's returns it unchanged."""
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    (a_local / "loop").symlink_to("loop")
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, "loop/x.md", scope="project_local")

    _assert_refused(out, projects, before, refusal=(REFUSAL, "file= could not be resolved"))


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_a_linked_parent_is_refused_when_resolution_returns_the_spelling(
    bm25_only_components, monkeypatch, projects
):
    """The parent probe alone: ``resolve()`` hands back the spelling and the leaf is missing.

    That is what a resolver that does not expand a link (3.13 on a loop, or a
    junction it leaves alone) returns. The spellings then agree and the leaf is
    no link, so only the linked parent can refuse the write.
    """
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    _link(a_local / "sub", projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    spelled = a_local / "sub" / "fresh.md"
    real_resolve = Path.resolve

    def _resolve(self, *args, **kwargs):
        return self if self == spelled else real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(spelled), scope="project_local")

    _assert_refused(out, projects, before)


# ---------------------------------------------------------------------------
# Link-free spellings: refused for `..` and empty, written otherwise
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_link_free_relative_dotdot_is_refused(bm25_only_components, monkeypatch, projects):
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    before = _snapshot(projects.a / ".memtomem")

    out = await _add(
        ctx, "../memories.local/x.md", scope="project_shared", confirm_project_shared=True
    )

    assert out.startswith("Error: "), out
    assert "'..'" in out, out
    assert _snapshot(projects.a / ".memtomem") == before


@pytest.mark.asyncio
async def test_absolute_dotdot_is_refused(bm25_only_components, monkeypatch, projects):
    comp, _ = bm25_only_components
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(projects.b_shared / ".." / "memories.local" / "x.md"))

    _assert_refused(out, projects, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("file", [".", "./", "/"])
async def test_file_naming_no_file_is_refused(bm25_only_components, monkeypatch, projects, file):
    comp, mem_dir = bm25_only_components
    ctx = _ctx(comp, monkeypatch, projects)
    before = sorted(p.name for p in mem_dir.parent.iterdir())

    out = await _add(ctx, file)

    assert out == "Error: file= names no file; nothing was written.", out
    assert sorted(p.name for p in mem_dir.parent.iterdir()) == before


@pytest.mark.skipif(sys.platform != "win32", reason="drive-relative spellings")
@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "."])
async def test_drive_only_file_is_refused(bm25_only_components, monkeypatch, projects, suffix):
    """``C:`` joined to the base is the base itself: it names no file (#3631 range review)."""
    comp, mem_dir = bm25_only_components
    ctx = _ctx(comp, monkeypatch, projects)
    before = sorted(p.name for p in mem_dir.parent.iterdir())

    out = await _add(ctx, mem_dir.drive + suffix)

    assert out == "Error: file= names no file; nothing was written.", out
    assert sorted(p.name for p in mem_dir.parent.iterdir()) == before


@pytest.mark.asyncio
async def test_resolved_absolute_path_into_another_registered_tier_still_writes(
    bm25_only_components, monkeypatch, projects
):
    """Spelling B's real tier directly from A's context is the caller's choice; it is kept."""
    comp, _ = bm25_only_components
    ctx = _ctx(comp, monkeypatch, projects)
    target = projects.b_local.resolve() / "new.md"

    out = await _add(ctx, str(target))

    assert out.startswith("Memory added to"), out
    assert target.is_file()
    chunks = await comp.storage.list_chunks_by_source(target)
    assert [(c.metadata.scope, c.metadata.project_root) for c in chunks] == [
        ("project_local", projects.b.resolve())
    ]


@pytest.mark.asyncio
async def test_relative_file_under_a_real_subdirectory_still_writes(
    bm25_only_components, monkeypatch, projects
):
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    (a_local / "sub").mkdir()
    ctx = _ctx(comp, monkeypatch, projects, a_local)

    out = await _add(ctx, "sub/x.md", scope="project_local")

    assert out.startswith("Memory added to"), out
    assert (a_local / "sub" / "x.md").is_file()
    assert await comp.storage.list_chunks_by_source(a_local / "sub" / "x.md")


@pytest.mark.asyncio
async def test_relative_file_goes_under_the_callers_project_override(
    bm25_only_components, monkeypatch, projects
):
    """An internal caller's override picks the project, ahead of the context (A here)."""
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    ctx = _ctx(comp, monkeypatch, projects, a_local)

    out, _stats = await memory_crud._mem_add_core(
        content="a note for project b",
        title=None,
        tags=None,
        file="x.md",
        namespace=None,
        template=None,
        ctx=ctx,
        scope="project_local",
        project_root_override=projects.b.resolve(),
        event_type="add",
    )

    assert out.startswith("Memory added to"), out
    assert (projects.b_local / "x.md").is_file()
    assert _snapshot(a_local) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("file", ["u.md", "./u.md", "dir//u.md", "dir/./u.md"])
async def test_user_relative_spellings_without_links_still_write(
    bm25_only_components, monkeypatch, projects, file
):
    comp, mem_dir = bm25_only_components
    (mem_dir / "dir").mkdir(exist_ok=True)
    ctx = _ctx(comp, monkeypatch, projects)

    out = await _add(ctx, file)

    assert out.startswith("Memory added to"), out
    assert (mem_dir / Path(file)).is_file()
    assert await comp.storage.list_chunks_by_source(mem_dir / Path(file))


@pytest.mark.asyncio
async def test_home_relative_spelling_still_writes(bm25_only_components, monkeypatch, projects):
    """``~`` is expanded, not judged: the home it names is the caller's own."""
    comp, mem_dir = bm25_only_components
    monkeypatch.setenv("HOME", str(mem_dir.parent))
    monkeypatch.setenv("USERPROFILE", str(mem_dir.parent))
    ctx = _ctx(comp, monkeypatch, projects)

    out = await _add(ctx, f"~/{mem_dir.name}/home.md")

    assert out.startswith("Memory added to"), out
    assert await comp.storage.list_chunks_by_source(mem_dir / "home.md")


@pytest.mark.asyncio
async def test_unresolvable_file_is_refused_without_its_path(
    bm25_only_components, monkeypatch, projects
):
    comp, mem_dir = bm25_only_components
    ctx = _ctx(comp, monkeypatch, projects)
    before = sorted(p.name for p in mem_dir.iterdir())

    out = await _add(ctx, str(mem_dir / "bad\x00name.md"))

    assert out == "Error: file= could not be resolved; nothing was written.", out
    assert sorted(p.name for p in mem_dir.iterdir()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_a_configured_directory_that_fails_to_resolve_is_not_named(
    bm25_only_components, monkeypatch, projects, batch
):
    """A registered directory swapped for a loop: 3.12's ``resolve()`` raises with its path.

    Injected, so the run does not depend on the interpreter's loop handling.
    """
    comp, mem_dir = bm25_only_components
    looped = projects.root / "looped"
    ctx = _ctx(comp, monkeypatch, projects, looped)
    real_resolve = Path.resolve

    def _resolve(self, *args, **kwargs):
        if self == looped:
            raise RuntimeError(f"Symlink loop from '{self}'")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve)
    before = sorted(p.name for p in mem_dir.iterdir())

    out = await _add(ctx, "note.md", batch=batch)

    assert out == (
        "Error: a configured memory directory could not be resolved; nothing was written."
    ), out
    assert sorted(p.name for p in mem_dir.iterdir()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["relative", "absolute"])
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_a_project_context_that_fails_to_resolve_is_not_named(
    bm25_only_components, monkeypatch, projects, batch, spelling
):
    """A project scope looks the context up before ``file=`` is validated (#3831).

    The lookup is the real one, unlike ``_ctx``'s; the loop is injected, so the
    run does not depend on the interpreter. Only the first ``resolve`` fails, and
    validation, which resolves the same directories and would give the same
    answer, must not be reached.
    """
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    looped = projects.b_dot / "looped"
    comp.config.indexing.project_memory_dirs = [a_local, looped]
    monkeypatch.chdir(projects.a)
    ctx = StubCtx(AppContext.from_components(comp))
    real_resolve = Path.resolve
    failed: list[Path] = []

    def _resolve(self, *args, **kwargs):
        if self == looped and not failed:
            failed.append(self)
            raise RuntimeError(f"Symlink loop from '{self}'")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve)
    validated: list[str] = []
    real_validate = memory_crud._validate_path

    def _validate(path_str, *args, **kwargs):
        validated.append(path_str)
        return real_validate(path_str, *args, **kwargs)

    monkeypatch.setattr(memory_crud, "_validate_path", _validate)
    before_a = _snapshot(projects.a / ".memtomem")
    before_b = _snapshot(projects.b_dot)

    file = "x.md" if spelling == "relative" else str(a_local.resolve() / "x.md")
    out = await _add(ctx, file, batch=batch, scope="project_local")

    assert failed == [looped]
    assert validated == []
    _assert_refused(
        out, projects, before_b, refusal="a configured memory directory could not be resolved"
    )
    assert _snapshot(projects.a / ".memtomem") == before_a


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_a_directory_that_fails_to_resolve_at_classification_is_not_named(
    bm25_only_components, monkeypatch, projects, batch
):
    """The target's tier is read after validation, from directories resolved again (#3831)."""
    from memtomem import config as config_mod

    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    ctx = _ctx(comp, monkeypatch, projects, a_local)
    failed: list[Path] = []

    def _raise(dirs):
        failed.append(projects.b_local)
        raise RuntimeError(f"Symlink loop from '{projects.b_local}'")

    monkeypatch.setattr(config_mod, "resolve_project_memory_dirs", _raise)
    before_a = _snapshot(projects.a / ".memtomem")
    before_b = _snapshot(projects.b_dot)

    out = await _add(ctx, "x.md", batch=batch, scope="project_local")

    assert failed == [projects.b_local]
    _assert_refused(
        out, projects, before_b, refusal="a configured memory directory could not be resolved"
    )
    assert _snapshot(projects.a / ".memtomem") == before_a


@pytest.mark.requires_symlinks
@pytest.mark.skipif(
    sys.version_info >= (3, 13) or sys.platform == "win32",
    reason="only POSIX 3.12's resolve() is known to raise on a loop",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True], ids=["add", "batch"])
async def test_a_looped_registration_is_not_named_by_a_project_scoped_add(
    bm25_only_components, monkeypatch, projects, batch
):
    """#3831 with a real loop on disk and nothing injected."""
    comp, _ = bm25_only_components
    a_local = _real_a_local(projects)
    looped = projects.b_dot / "looped"
    looped.symlink_to("looped")
    comp.config.indexing.project_memory_dirs = [a_local, looped]
    monkeypatch.chdir(projects.a)
    ctx = StubCtx(AppContext.from_components(comp))
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, "x.md", batch=batch, scope="project_local")

    _assert_refused(
        out, projects, before, refusal="a configured memory directory could not be resolved"
    )
    assert _snapshot(a_local) == {}


@pytest.mark.requires_symlinks
@pytest.mark.asyncio
async def test_mem_delete_source_file_keeps_its_answer(bm25_only_components, monkeypatch, projects):
    """``mem_delete`` matches stored keys; the spelling rule is not applied to it."""
    comp, _ = bm25_only_components
    c = projects.root / "project-c"
    c.mkdir()
    _link(c / "notes", projects.b_local)
    ctx = _ctx(comp, monkeypatch, projects)

    out = await memory_crud.mem_delete(source_file=str(c / "notes" / "x.md"), ctx=ctx)

    assert "is not an indexed source file" in out, out


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
@pytest.mark.asyncio
async def test_windows_junction_into_another_tier_is_refused(
    bm25_only_components, monkeypatch, projects
):
    import _winapi  # type: ignore[import-not-found]

    comp, _ = bm25_only_components
    _winapi.CreateJunction(str(projects.b_local), str(projects.a_local))
    ctx = _ctx(comp, monkeypatch, projects)
    before = _snapshot(projects.b_dot)

    out = await _add(ctx, str(projects.a_local / "x.md"), scope="project_local")

    _assert_refused(out, projects, before)


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        (PurePosixPath("/m/x.md"), PurePosixPath("/m/x.md"), True),
        (PurePosixPath("/m/X.md"), PurePosixPath("/m/x.md"), False),
        (PurePosixPath("//m/x.md"), PurePosixPath("/m/x.md"), False),
        (PureWindowsPath("c:/m/x.md"), PureWindowsPath("C:/m/x.md"), True),
        (PureWindowsPath("C:/M/x.md"), PureWindowsPath("C:/m/x.md"), False),
        (PureWindowsPath("C:/RUNNER~1/x.md"), PureWindowsPath("C:/runneradmin/x.md"), False),
        (PureWindowsPath("//Server/Share/m/x.md"), PureWindowsPath("//server/share/m/x.md"), False),
        (PureWindowsPath("//server/share/m/x.md"), PureWindowsPath("//server/share/m/x.md"), True),
        (PurePosixPath("a/b"), PurePosixPath("c/b"), False),
        (PurePosixPath("a/b"), PurePosixPath("/a/b"), False),
    ],
)
def test_same_spelling(a, b, same):
    assert memory_crud._same_spelling(a, b) is same
