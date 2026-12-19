"""An append's read is bound to the path its caller resolved and gated (#2819, #3327).

Every append caller resolves its target once, runs its gates on that path, takes
its locks, and then reads the file for the privacy preflight
(``memory_writer.read_for_append``). The read used to open the path by name,
following whatever stood on it by then: a leaf replaced by a symlink to a
``project_shared`` file, or a parent directory replaced by a link into another
tier, carried the read, and with it the append (#3289 binds the append to what
was read) and the re-index (#3320), into a file the gates never judged. The read
now walks the resolved path by descriptor without following a link, or on a
platform without that walk, opens it and asks the descriptor which file it
holds; a link anywhere on the path refuses the write with nothing written.

Each swap here is made by wrapping ``read_for_append``: after the gates and the
locks, immediately before the read. Every test asserts that the wrapper ran, so
a refusal from an earlier check cannot pass for this one.
"""

from __future__ import annotations

import errno
import os
import sys
from pathlib import Path

import portalocker
import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx
from memtomem import privacy
from memtomem.context import _atomic
from memtomem.server.context import AppContext
from memtomem.server.tools import memory_crud
from memtomem.storage.source_holds import REDACTION_BLOCKED_HOLD
from memtomem.storage.sqlite_helpers import norm_path
from memtomem.tools import memory_mutation, memory_writer
from memtomem.tools.memory_writer import SourcePathChangedError, read_for_append
from memtomem.web.app import create_app
from memtomem.web.deps import require_configured

_CLEAN_A = "## A\n\nAlphaword entry about deploys\n"
_TEAM = "## Team\n\nTeamword shared conventions\n"
_ENTRY = "Gammaword entry"
# ``memory_mutation.unverified_read_detail``: the refusal the read's own handlers give,
# not a generic error a tool wrapper would make of the exception.
_UNVERIFIED = "could not be verified for reading; nothing was written."
# The preflight's own refusal for a path that resolves elsewhere than the read (#3291).
_RELINKED = "now resolves to a different location than when it was read"

posix_walk = pytest.mark.skipif(
    not memory_writer._WALKS, reason="the descriptor walk needs dir_fd and O_SEARCH/O_PATH"
)


@pytest.fixture(autouse=True)
def _reset_counters():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


def _link_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:  # Windows without symlink privilege
        pytest.skip(f"cannot create symlink: {exc}")


def _register(comp, root: Path) -> Path:
    pdir = root / ".memtomem" / "memories"
    pdir.mkdir(parents=True)
    comp.config.indexing.project_memory_dirs = [pdir]
    return pdir


def _holds(comp) -> dict[str, str]:
    rows = comp.storage._get_db().execute("SELECT source_file, reason FROM held_sources")
    return {row[0]: row[1] for row in rows.fetchall()}


async def _rows(comp, key: str) -> list[str]:
    """The rows stored under ``key``, a ``norm_path`` taken while the path was still a file."""
    # ``as_stored``: the key as given, not normalised again through a link on its path.
    chunks = await comp.storage.list_chunks_by_source(Path(key), limit=None, as_stored=True)
    return sorted(c.content for c in chunks)


def _swap_before_the_read(monkeypatch, swap) -> list[Path]:
    """Run ``swap`` once, right before the first ``read_for_append``; return the paths read."""
    real = memory_writer.read_for_append
    reads: list[Path] = []

    def wrapped(path):
        if not reads:
            swap()
        reads.append(path)
        return real(path)

    monkeypatch.setattr(memory_writer, "read_for_append", wrapped)
    return reads


def _leaf_to_link(leaf: Path, target: Path, aside: Path):
    def swap() -> None:
        leaf.rename(aside)
        _link_or_skip(leaf, target)

    return swap


def _leaf_to_directory(monkeypatch) -> list[Path]:
    """Put a directory where the leaf was (#3995), once, right before the first read."""
    real = memory_writer.read_for_append
    reads: list[Path] = []

    def wrapped(path):
        if not reads:
            if path.exists():
                path.rename(path.with_name(path.name + ".aside"))
            path.mkdir()
        reads.append(path)
        return real(path)

    monkeypatch.setattr(memory_writer, "read_for_append", wrapped)
    return reads


async def _shared_team_file(comp, tmp_path: Path) -> Path:
    pdir = _register(comp, tmp_path / "proj")
    team = pdir / "team.md"
    team.write_text(_TEAM, encoding="utf-8")
    stats = await comp.index_engine.index_file(team, ingress_guarded=True)
    assert stats.indexed_chunks == 1, stats
    return team


def _web_client(comp):
    app = create_app(lifespan=None, mode="dev")
    for name in ("storage", "index_engine", "search_pipeline", "config"):
        setattr(app.state, name, getattr(comp, name))
    app.state.project_root = None
    app.state.csrf_enforce = False
    app.dependency_overrides[require_configured] = lambda: None
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    )


# --- through the tools --------------------------------------------------------


async def test_mem_add_to_a_user_file_relinked_to_a_shared_file_writes_nothing(
    bm25_only_components, tmp_path, monkeypatch
):
    """#3327: the leaf becomes a link to a registered ``project_shared`` file after the gates."""
    comp, mem_dir = bm25_only_components
    team = await _shared_team_file(comp, tmp_path)
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    stats = await comp.index_engine.index_file(alpha, ingress_guarded=True)
    assert stats.indexed_chunks == 1, stats
    aside = tmp_path / "moved-alpha.md"
    team_key, alpha_key = norm_path(team), norm_path(alpha)
    team_rows, alpha_rows = await _rows(comp, team_key), await _rows(comp, alpha_key)
    assert team_rows and alpha_rows
    reads = _swap_before_the_read(monkeypatch, _leaf_to_link(alpha, team, aside))

    result = await memory_crud.mem_add(  # type: ignore[arg-type]
        content=_ENTRY, file=str(alpha), ctx=StubCtx(AppContext.from_components(comp))
    )

    assert reads == [alpha], "the read was never reached"
    assert result.startswith("Error:"), result
    assert _UNVERIFIED in result, result
    assert str(team) not in result, "the refusal names the link's target"
    assert team.read_text(encoding="utf-8") == _TEAM
    assert aside.read_text(encoding="utf-8") == _CLEAN_A
    assert await _rows(comp, team_key) == team_rows
    assert await _rows(comp, alpha_key) == alpha_rows
    # Nothing was read, so neither source is held.
    assert _holds(comp) == {}


@pytest.mark.parametrize(
    "reader",
    [
        pytest.param("walk", marks=posix_walk),
        # Windows has no walk; on POSIX the same branch is forced. A missing leaf
        # under a relinked parent then reads as a new file, and the preflight's
        # resolution check refuses it instead.
        pytest.param(
            "by_handle",
            marks=pytest.mark.skipif(
                sys.platform == "win32",
                reason=("Windows refuses to rename a directory holding the open sidecar"),
            ),
        ),
    ],
)
async def test_a_day_file_whose_directory_is_relinked_writes_nothing(
    bm25_only_components, tmp_path, monkeypatch, reader
):
    """A parent directory replaced by a link into a shared tier carries no new day file there."""
    if reader == "by_handle":
        monkeypatch.setattr(memory_writer, "_WALKS", False)
    comp, mem_dir = bm25_only_components
    team = await _shared_team_file(comp, tmp_path)
    pdir = team.parent
    aside = tmp_path / "moved-memories"

    def swap() -> None:
        mem_dir.rename(aside)
        _link_or_skip(mem_dir, pdir, directory=True)

    reads = _swap_before_the_read(monkeypatch, swap)

    result = await memory_crud.mem_add(  # type: ignore[arg-type]
        content=_ENTRY, ctx=StubCtx(AppContext.from_components(comp))
    )

    assert len(reads) == 1 and reads[0].parent == mem_dir, reads
    assert result.startswith("Error:"), result
    assert (_UNVERIFIED if reader == "walk" else _RELINKED) in result, result
    # ``.team.md.lock`` is the sidecar the setup's index pass took.
    assert sorted(p.name for p in pdir.glob("*.md")) == ["team.md"]
    assert team.read_text(encoding="utf-8") == _TEAM
    assert list(aside.glob("*.md")) == []


async def test_a_path_put_back_before_the_read_takes_the_entry_where_it_was_judged(
    bm25_only_components, tmp_path, monkeypatch
):
    """A link present only before the read is not seen by it: the entry lands in the judged file."""
    comp, mem_dir = bm25_only_components
    team = await _shared_team_file(comp, tmp_path)
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    aside = tmp_path / "moved-alpha.md"

    def swap_and_restore() -> None:
        _leaf_to_link(alpha, team, aside)()
        alpha.unlink()
        aside.rename(alpha)

    reads = _swap_before_the_read(monkeypatch, swap_and_restore)

    result = await memory_crud.mem_add(  # type: ignore[arg-type]
        content=_ENTRY, file=str(alpha), ctx=StubCtx(AppContext.from_components(comp))
    )

    assert reads == [alpha]
    assert result.startswith("Memory added"), result
    assert _ENTRY in alpha.read_text(encoding="utf-8")
    assert team.read_text(encoding="utf-8") == _TEAM


async def test_mem_batch_add_through_a_relinked_leaf_writes_nothing(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, mem_dir = bm25_only_components
    team = await _shared_team_file(comp, tmp_path)
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    aside = tmp_path / "moved-alpha.md"
    reads = _swap_before_the_read(monkeypatch, _leaf_to_link(alpha, team, aside))

    result = await memory_crud.mem_batch_add(  # type: ignore[arg-type]
        entries=[{"key": "one", "value": _ENTRY}],
        file=str(alpha),
        ctx=StubCtx(AppContext.from_components(comp)),
    )

    assert reads == [alpha], "the read was never reached"
    assert _UNVERIFIED in result, result
    assert team.read_text(encoding="utf-8") == _TEAM
    assert aside.read_text(encoding="utf-8") == _CLEAN_A


async def test_web_add_through_a_relinked_leaf_is_refused_with_409(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, mem_dir = bm25_only_components
    team = await _shared_team_file(comp, tmp_path)
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    aside = tmp_path / "moved-alpha.md"
    reads = _swap_before_the_read(monkeypatch, _leaf_to_link(alpha, team, aside))

    async with _web_client(comp) as client:
        resp = await client.post("/api/add", json={"content": _ENTRY, "file": alpha.name})

    assert reads == [alpha], "the read was never reached"
    assert resp.status_code == 409, resp.text
    body = resp.json()["detail"]
    assert body["detail"] == "index_blocked", body
    assert body["written"] is False, body
    assert _UNVERIFIED in body["message"], body
    assert str(team) not in resp.text
    assert team.read_text(encoding="utf-8") == _TEAM
    assert aside.read_text(encoding="utf-8") == _CLEAN_A


async def test_mem_add_to_a_leaf_that_became_a_directory_writes_nothing(
    bm25_only_components, monkeypatch
):
    """#3995: the leaf becomes a directory after the gates; a clean refusal, not an exception."""
    comp, mem_dir = bm25_only_components
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    reads = _leaf_to_directory(monkeypatch)

    result = await memory_crud.mem_add(  # type: ignore[arg-type]
        content=_ENTRY, file=str(alpha), ctx=StubCtx(AppContext.from_components(comp))
    )

    assert reads == [alpha], "the read was never reached"
    assert result.startswith("Error:") and _UNVERIFIED in result, result
    assert alpha.is_dir() and list(alpha.iterdir()) == []
    assert (mem_dir / "alpha.md.aside").read_text(encoding="utf-8") == _CLEAN_A
    assert _holds(comp) == {}


async def test_web_add_to_a_leaf_that_became_a_directory_is_refused_with_409(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    alpha = mem_dir / "alpha.md"
    alpha.write_text(_CLEAN_A, encoding="utf-8")
    reads = _leaf_to_directory(monkeypatch)

    async with _web_client(comp) as client:
        resp = await client.post("/api/add", json={"content": _ENTRY, "file": alpha.name})

    assert reads == [alpha], "the read was never reached"
    assert resp.status_code == 409, resp.text
    body = resp.json()["detail"]
    assert body["detail"] == "index_blocked", body
    assert body["written"] is False, body
    assert _UNVERIFIED in body["message"], body
    assert alpha.is_dir() and list(alpha.iterdir()) == []
    assert (mem_dir / "alpha.md.aside").read_text(encoding="utf-8") == _CLEAN_A


async def test_web_promote_to_a_leaf_that_became_a_directory_keeps_the_entry(
    bm25_only_components, monkeypatch
):
    comp, mem_dir = bm25_only_components
    await comp.storage.scratch_set("note", "zqpromoted")
    reads = _leaf_to_directory(monkeypatch)

    async with _web_client(comp) as client:
        resp = await client.post("/api/scratch/note/promote", json={})

    assert len(reads) == 1 and reads[0].parent == mem_dir, reads
    assert resp.status_code == 409, resp.text
    body = resp.json()["detail"]
    assert body["detail"] == "index_blocked", body
    assert _UNVERIFIED in body["message"], body
    assert reads[0].is_dir() and list(reads[0].iterdir()) == []
    entry = await comp.storage.scratch_get("note")
    assert entry is not None and entry["value"] == "zqpromoted"
    assert entry["promoted"] is False, entry


@posix_walk
async def test_a_summary_directory_relinked_before_the_read_writes_nothing(
    components, memory_dir, tmp_path, monkeypatch
):
    """The consolidation summary's new file (#2804): its directory relinked at the read."""
    from memtomem.models import Chunk, ChunkMetadata
    from memtomem.server.tools.consolidation import mem_consolidate, mem_consolidate_apply
    from tests.test_tools_logic import _fake_ctx

    storage = components.storage
    elsewhere = tmp_path / "proj" / ".memtomem" / "memories" / "sub"
    elsewhere.mkdir(parents=True)
    components.config.indexing.project_memory_dirs = [elsewhere.parent]
    notes = memory_dir / "notes.md"
    await storage.upsert_chunks(
        [
            Chunk(
                content=f"original note {i}",
                metadata=ChunkMetadata(source_file=notes),
                embedding=[0.1] * 1024,
            )
            for i in range(3)
        ]
    )
    ctx = _fake_ctx(components)
    await mem_consolidate(min_group_size=2, ctx=ctx)
    kept = await storage.scratch_get("consolidation_groups")
    consolidated = memory_dir / "consolidated"

    def swap() -> None:
        if consolidated.exists():
            consolidated.rename(tmp_path / "moved-consolidated")
        _link_or_skip(consolidated, elsewhere, directory=True)

    reads = _swap_before_the_read(monkeypatch, swap)

    out = await mem_consolidate_apply(group_id=0, summary="the summary", ctx=ctx)

    assert len(reads) == 1 and reads[0].parent == consolidated, reads
    assert out.startswith("Error: ") and _UNVERIFIED in out, out
    assert list(elsewhere.iterdir()) == []
    [run] = await storage.maintenance_run_latest(kind="consolidate_apply")
    assert run["status"] == "error"
    relations = storage._get_db().execute("SELECT COUNT(*) FROM chunk_relations").fetchone()[0]
    assert relations == 0
    assert (await storage.scratch_get("consolidation_groups"))["value"] == kept["value"]


# --- the read itself ----------------------------------------------------------


@pytest.fixture
def no_resolution(monkeypatch):
    """Fail any resolution taken by the bound read: it judges under the path it was given."""

    def resolve(path):
        raise AssertionError(f"the bound read resolved {path} again")

    monkeypatch.setattr(memory_writer, "resolve_path", resolve)


@posix_walk
def test_a_link_at_the_leaf_is_refused(tmp_path):
    real = tmp_path / "real.md"
    real.write_text(_CLEAN_A, encoding="utf-8")
    leaf = tmp_path / "leaf.md"
    _link_or_skip(leaf, real)

    with pytest.raises(SourcePathChangedError):
        read_for_append(leaf)


@posix_walk
def test_a_link_on_a_parent_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "note.md").write_text(_CLEAN_A, encoding="utf-8")
    _link_or_skip(tmp_path / "linked", real, directory=True)

    with pytest.raises(SourcePathChangedError):
        read_for_append(tmp_path / "linked" / "note.md")
    with pytest.raises(SourcePathChangedError):
        read_for_append(tmp_path / "linked" / "absent.md")


@posix_walk
def test_a_directory_at_the_leaf_is_refused(tmp_path):
    """#3995: ``O_RDONLY`` opens a directory; the file object is what refuses it."""
    leaf = tmp_path / "leaf.md"
    leaf.mkdir()

    with pytest.raises(SourcePathChangedError):
        read_for_append(leaf)
    assert leaf.is_dir() and list(leaf.iterdir()) == []


@posix_walk
def test_a_file_where_a_directory_should_be_is_refused(tmp_path):
    (tmp_path / "plain").write_text("x", encoding="utf-8")

    with pytest.raises(SourcePathChangedError):
        read_for_append(tmp_path / "plain" / "note.md")


@pytest.mark.usefixtures("no_resolution")
@pytest.mark.parametrize("missing", ["leaf", "parent"])
def test_a_missing_leaf_or_parent_reads_as_a_new_file(tmp_path, missing):
    path = tmp_path / "note.md" if missing == "leaf" else tmp_path / "new" / "note.md"

    judged = read_for_append(path)

    assert judged.existed is False
    assert judged.data == b""
    assert judged.identity is None
    assert judged.source_path == path


@pytest.mark.usefixtures("no_resolution")
def test_an_existing_file_is_read_whole_under_the_given_path(tmp_path, monkeypatch):
    """No size bound here: the preflight judges the whole file (#3916)."""
    import memtomem.indexing.engine as engine_mod

    monkeypatch.setattr(engine_mod, "_MAX_INDEX_FILE_BYTES", 4)
    path = tmp_path / "note.md"
    path.write_bytes(_CLEAN_A.encode())

    judged = read_for_append(path)

    assert judged.existed is True
    assert judged.data == _CLEAN_A.encode()
    assert judged.source_path == path
    info = os.stat(path)
    if info.st_ino:
        assert judged.identity == (info.st_dev, info.st_ino)


def test_a_relative_path_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("note.md").write_text(_CLEAN_A, encoding="utf-8")

    with pytest.raises(SourcePathChangedError):
        read_for_append(Path("note.md"))


# --- the read without a walk (as on Windows) ----------------------------------


@pytest.fixture
def by_handle(monkeypatch):
    if sys.platform == "win32":
        return
    fd = os.open(os.devnull, os.O_RDONLY)
    try:
        named = memory_writer._descriptor_path(fd)
    finally:
        os.close(fd)
    if named is None:
        pytest.skip("this platform cannot name an open descriptor's file")
    monkeypatch.setattr(memory_writer, "_WALKS", False)


@pytest.mark.usefixtures("by_handle")
def test_by_handle_a_directory_at_the_leaf_is_refused(tmp_path):
    """#3995: POSIX answers ``EISDIR`` at ``open``; Windows answers ``EACCES`` (handled above)."""
    leaf = tmp_path / "leaf.md"
    leaf.mkdir()

    with pytest.raises(SourcePathChangedError):
        read_for_append(leaf)


@pytest.mark.usefixtures("by_handle")
def test_by_handle_a_link_at_the_leaf_is_refused(tmp_path):
    real = tmp_path / "real.md"
    real.write_text(_CLEAN_A, encoding="utf-8")
    leaf = tmp_path / "leaf.md"
    _link_or_skip(leaf, real)

    with pytest.raises(SourcePathChangedError) as info:
        read_for_append(leaf)

    assert str(real) not in str(info.value), "the refusal names the link's target"


@pytest.mark.usefixtures("by_handle", "no_resolution")
def test_by_handle_a_plain_file_is_read(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(_CLEAN_A.encode())

    judged = read_for_append(path)

    assert judged.data == _CLEAN_A.encode()
    assert judged.source_path == path


@pytest.mark.usefixtures("by_handle")
def test_by_handle_a_link_gone_before_the_check_is_still_refused(tmp_path, monkeypatch):
    """The link is there for the open and removed before the descriptor is asked."""
    real = tmp_path / "real.md"
    real.write_text("## Other\n\nOtherword\n", encoding="utf-8")
    leaf = tmp_path / "leaf.md"
    leaf.write_text(_CLEAN_A, encoding="utf-8")
    aside = tmp_path / "moved-leaf.md"
    leaf.rename(aside)
    _link_or_skip(leaf, real)
    real_descriptor_path = memory_writer._descriptor_path
    asked: list[int] = []

    def descriptor_path(fd):
        asked.append(fd)
        leaf.unlink()
        aside.rename(leaf)
        return real_descriptor_path(fd)

    monkeypatch.setattr(memory_writer, "_descriptor_path", descriptor_path)
    read: list[object] = []
    real_pre_image_of = memory_writer._pre_image_of

    def pre_image_of(f, **kwargs):
        read.append(f)
        return real_pre_image_of(f, **kwargs)

    monkeypatch.setattr(memory_writer, "_pre_image_of", pre_image_of)

    with pytest.raises(SourcePathChangedError):
        read_for_append(leaf)
    assert asked, "the descriptor was never asked"
    assert read == [], "bytes were read before the descriptor was checked"


@pytest.mark.usefixtures("by_handle")
def test_by_handle_an_unnamed_descriptor_falls_back_to_the_read_by_path(tmp_path, monkeypatch):
    """Where the platform cannot name the file, the read is today's, resolution and all."""
    real = tmp_path / "real.md"
    real.write_bytes(_CLEAN_A.encode())
    leaf = tmp_path / "leaf.md"
    _link_or_skip(leaf, real)
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda _fd: None)

    judged = read_for_append(leaf)

    assert judged.data == _CLEAN_A.encode()
    # The bytes are the link target's, so they are judged, and held, under its path.
    assert judged.source_path == real.resolve()


@pytest.mark.usefixtures("by_handle")
async def test_by_handle_the_unbound_read_holds_the_source_its_bytes_came_from(
    bm25_only_components, tmp_path, monkeypatch
):
    """R3-B1: a refusal of bytes read through a link holds the link target, not the link's path."""
    from test_preflight_judges_read_resolution import _indexed_doc_then_label

    comp, mem_dir = bm25_only_components
    shared = await _indexed_doc_then_label(comp, _register(comp, tmp_path / "proj"))
    leaf = mem_dir / "leaf.md"
    _link_or_skip(leaf, shared)
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda _fd: None)

    refusal, _judged = await memory_mutation.preflight_refusal(
        comp.index_engine, leaf, op="add", needs_valve=False, surface="mcp"
    )

    assert refusal is not None
    assert _holds(comp) == {norm_path(shared): REDACTION_BLOCKED_HOLD}


@pytest.mark.usefixtures("by_handle")
def test_by_handle_a_directory_answered_with_eacces_is_a_changed_path(tmp_path, monkeypatch):
    """Windows answers an open of a directory with ``EACCES``; that is the path changing."""
    path = tmp_path / "note.md"
    path.mkdir()

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(memory_writer, "open", denied, raising=False)

    with pytest.raises(SourcePathChangedError):
        read_for_append(path)


@pytest.mark.usefixtures("by_handle")
def test_by_handle_a_genuine_permission_error_raises_as_it_came(tmp_path, monkeypatch):
    path = tmp_path / "note.md"
    path.write_text(_CLEAN_A, encoding="utf-8")

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied", str(path))

    monkeypatch.setattr(memory_writer, "open", denied, raising=False)

    with pytest.raises(PermissionError) as info:
        read_for_append(path)
    assert not isinstance(info.value, SourcePathChangedError)


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows' own answers")


@windows_only
def test_on_windows_a_directory_at_the_path_is_a_changed_path(tmp_path):
    path = tmp_path / "note.md"
    path.mkdir()

    with pytest.raises(SourcePathChangedError):
        read_for_append(path)


@windows_only
def test_on_windows_a_file_where_a_directory_should_be_reads_as_absent(tmp_path):
    """Windows answers ``ENOENT`` here (no walk to tell it from absence); the create refuses later."""
    (tmp_path / "plain").write_text("x", encoding="utf-8")

    judged = read_for_append(tmp_path / "plain" / "note.md")

    assert judged.existed is False


@posix_walk
@pytest.mark.parametrize("swap", ["parent", "leaf", "sidecar"])
async def test_mem_add_does_not_create_entries_through_a_link_before_lock(
    bm25_only_components, tmp_path, monkeypatch, swap
):
    comp, mem_dir = bm25_only_components
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    target = mem_dir / "nested" / "note.md"
    real_lock = _atomic.async_writable_memory_file_lock
    calls = []

    def relink(path, **kwargs):
        calls.append(path)
        if swap == "parent":
            mem_dir.rename(tmp_path / "aside")
            _link_or_skip(mem_dir, outside, directory=True)
        else:
            target.parent.mkdir()
            if swap == "leaf":
                _link_or_skip(target, outside / "other.md")
            else:
                _link_or_skip(target.parent / ".note.md.lock", outside / "other.lock")
        return real_lock(path, **kwargs)

    monkeypatch.setattr(_atomic, "async_writable_memory_file_lock", relink)
    result = await memory_crud.mem_add(
        content=_ENTRY, file=str(target), ctx=StubCtx(AppContext.from_components(comp))
    )
    assert calls == [target]
    assert list(outside.iterdir()) == []
    assert result.startswith("Error:"), result
    assert not target.exists()


@pytest.mark.parametrize("relinked_to", ["other.md", "note.md"], ids=["other file", "loop"])
@pytest.mark.parametrize("tool", ["mem_add", "mem_batch_add"])
async def test_the_in_process_append_lock_is_the_gated_file_s(
    bm25_only_components, monkeypatch, tool, relinked_to
):
    """A link swapped in after the gates does not move the L1 lock to its target (#4161)."""
    comp, mem_dir = bm25_only_components
    target = mem_dir.resolve() / "note.md"
    app = AppContext.from_components(comp)
    gated_lock = app.get_memory_file_lock(target)
    real = AppContext.get_memory_file_lock
    taken = []

    def relink_then_lock(self, path):
        if not taken:
            _link_or_skip(target, mem_dir / relinked_to)
        taken.append(real(self, path))
        return taken[-1]

    monkeypatch.setattr(AppContext, "get_memory_file_lock", relink_then_lock)
    if tool == "mem_add":
        result = await memory_crud.mem_add(content=_ENTRY, file=str(target), ctx=StubCtx(app))
    else:
        result = await memory_crud.mem_batch_add(
            entries=[{"key": "k", "value": _ENTRY}], file=str(target), ctx=StubCtx(app)
        )

    assert taken == [gated_lock]
    assert result.startswith("Error:"), result
    assert not (mem_dir / "other.md").exists()


@posix_walk
async def test_append_locks_keep_the_gated_key_when_the_leaf_changes(tmp_path):
    target = (tmp_path / "note.md").resolve()
    runtime_lock = _atomic._detached_lock_path(target)
    adjacent = _atomic.memory_lock_path(target)
    _link_or_skip(target, tmp_path / "other.md")

    async with _atomic.async_writable_memory_file_lock(target, timeout=1, resolved_append=True):
        assert _atomic._intra_async_lock_for(runtime_lock).locked()
        assert _atomic._intra_async_lock_for(adjacent).locked()
        assert adjacent.is_file()
        assert not _atomic.memory_lock_path(target).exists()


@posix_walk
def test_append_lock_creates_missing_parents_under_the_held_directory(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "memories"
    root.mkdir()
    moved = tmp_path / "moved"
    outside = tmp_path / "outside"
    outside.mkdir()
    lock = root / "nested" / ".note.md.lock"
    real_mkdir = os.mkdir

    def swap_before_mkdir(name, mode, *, dir_fd=None):
        if name == "nested":
            root.rename(moved)
            _link_or_skip(root, outside, directory=True)
        return real_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "mkdir", swap_before_mkdir)
    os.close(memory_writer.open_append_sidecar(lock))
    assert (moved / "nested" / lock.name).is_file()
    assert list(outside.iterdir()) == []


def test_append_lock_without_dir_fd_refuses_a_visible_redirect(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_writer, "_HAS_DIR_FD", False)
    root = tmp_path.resolve()
    outside = root / "outside"
    outside.mkdir()
    _link_or_skip(root / "alias", outside, directory=True)
    with pytest.raises(SourcePathChangedError):
        memory_writer.open_append_sidecar(root / "alias" / "nested" / ".note.md.lock")
    assert list(outside.iterdir()) == []

    lock = root / "plain" / ".note.md.lock"
    os.close(memory_writer.open_append_sidecar(lock))
    assert lock.is_file()


# --- the held adjacent lock must still be the one at the path (#4162) -----------------
#
# The sidecar is opened before the flock is waited for, so a parent renamed away and
# replaced in between leaves the flock on an inode in the moved directory while the
# preflight and the append walk the replacement. The swap here is made right after the
# real flock on the adjacent sidecar succeeds, so a check placed before the flock, or
# in the opener, would not see it.

_real_lock = portalocker.lock
not_on_windows = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows refuses to rename a directory holding an open lock"
)


def _swap_after_the_sidecar_flock(monkeypatch, sidecar: Path, swap) -> list[bool]:
    """Run ``swap`` once, right after the flock on ``sidecar`` is taken; return what fired.

    A flock that is not the sidecar's (the runtime lock, taken first, when a fresh
    append's sidecar does not exist yet) is passed through.
    """
    fired: list[bool] = []

    def lock_then_swap(fp, flags, *args, **kwargs):
        result = _real_lock(fp, flags, *args, **kwargs)
        if not fired:
            try:
                named = os.stat(sidecar)
            except OSError:
                named = None
            if named is not None and os.path.samestat(os.fstat(fp.fileno()), named):
                fired.append(True)
                swap()
        return result

    monkeypatch.setattr(_atomic.portalocker, "lock", lock_then_swap)
    return fired


def _replace_parent(root: Path, moved: Path, replacement: str, sidecar_name: str):
    def swap() -> None:
        root.rename(moved)
        root.mkdir()
        if replacement == "own_sidecar":
            (root / sidecar_name).write_bytes(b"")

    return swap


@not_on_windows
@pytest.mark.parametrize("replacement", ["empty", "own_sidecar"])
@pytest.mark.parametrize("has_dir_fd", [True, False], ids=["dir_fd", "by_path"])
async def test_append_lock_held_in_a_moved_parent_is_refused(
    tmp_path, monkeypatch, replacement, has_dir_fd
):
    if not has_dir_fd:
        monkeypatch.setattr(memory_writer, "_HAS_DIR_FD", False)
    root = tmp_path.resolve() / "memories"
    root.mkdir()
    target = root / "note.md"
    sidecar = _atomic.memory_lock_path(target)
    moved = tmp_path.resolve() / "moved"
    fired = _swap_after_the_sidecar_flock(
        monkeypatch, sidecar, _replace_parent(root, moved, replacement, sidecar.name)
    )
    entered: list[bool] = []

    with pytest.raises(_atomic.AppendLockError):
        async with _atomic.async_writable_memory_file_lock(target, timeout=1, resolved_append=True):
            entered.append(True)  # pragma: no cover - the refusal comes first

    assert fired == [True], "the swap never ran"
    assert entered == []
    assert not target.exists()
    # The flock the refused acquire took is released, on the inode it sat on.
    with open(moved / sidecar.name, "r+b") as fp:
        _real_lock(fp, portalocker.LOCK_EX | portalocker.LOCK_NB)
        portalocker.unlock(fp)
    # And the in-process guard: the same call again takes the replacement's lock.
    async with _atomic.async_writable_memory_file_lock(target, timeout=1, resolved_append=True):
        entered.append(True)
    assert entered == [True]
    assert fired == [True]


@not_on_windows
async def test_mem_add_does_not_write_into_a_parent_that_replaced_the_locked_one(
    bm25_only_components, tmp_path, monkeypatch
):
    comp, mem_dir = bm25_only_components
    target = mem_dir.resolve() / "note.md"
    sidecar = _atomic.memory_lock_path(target)
    fired = _swap_after_the_sidecar_flock(
        monkeypatch, sidecar, _replace_parent(mem_dir, tmp_path / "moved", "empty", sidecar.name)
    )
    app = AppContext.from_components(comp)

    first = await memory_crud.mem_add(content=_ENTRY, file=str(target), ctx=StubCtx(app))

    assert fired == [True], "the swap never ran"
    assert first.startswith("Error:"), first
    assert "could not be confirmed" in first, first
    assert str(target) not in first, "the refusal names the path"
    assert list(mem_dir.iterdir()) == [], "the replacement directory received a write"

    second = await memory_crud.mem_add(content=_ENTRY, file=str(target), ctx=StubCtx(app))

    assert second.startswith("Memory added"), second
    assert target.is_file()


def _held_sidecar(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


def _no_inode(info: os.stat_result) -> os.stat_result:
    return os.stat_result((info.st_mode, 0, info.st_dev, *tuple(info)[3:]))


# The unit tests below never rename or remove a file they hold open: Windows refuses it.
# The descriptor is on ``held.lock``; ``.note.md.lock`` is the path under test.


def test_a_sidecar_still_at_its_path_is_confirmed(tmp_path):
    lock = tmp_path / ".note.md.lock"
    fd = _held_sidecar(lock)
    try:
        _atomic._require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


@pytest.mark.parametrize("stand_in", ["absent", "other_file", "directory", "link"])
def test_a_sidecar_that_is_no_longer_at_its_path_is_refused(tmp_path, stand_in):
    lock = tmp_path / ".note.md.lock"
    held = tmp_path / "held.lock"
    fd = _held_sidecar(held)
    try:
        if stand_in == "other_file":
            lock.write_bytes(b"")
        elif stand_in == "directory":
            lock.mkdir()
        elif stand_in == "link":
            _link_or_skip(lock, held)
        with pytest.raises(_atomic.AppendLockError):
            _atomic._require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)


def test_a_failed_lookup_of_the_sidecar_is_the_same_refusal(tmp_path, monkeypatch):
    lock = tmp_path / ".note.md.lock"
    fd = _held_sidecar(lock)
    real_stat = os.stat

    def denied(path, *args, **kwargs):
        if path == lock:
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_stat(path, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "stat", denied)
        with pytest.raises(_atomic.AppendLockError) as info:
            _atomic._require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)
    assert isinstance(info.value.__cause__, PermissionError)


@pytest.mark.parametrize("unknown_side", ["held", "named"])
def test_a_sidecar_with_no_identity_cannot_be_compared_and_is_accepted(
    tmp_path, monkeypatch, unknown_side
):
    """The limit, pinned: where either side's ``st_ino`` is 0 the identity is unknown.

    A different regular file stands at the path, which is refused when both sides
    report an inode (``other_file`` above); zero on exactly one side must not be.
    """
    lock = tmp_path / ".note.md.lock"
    lock.write_bytes(b"")
    fd = _held_sidecar(tmp_path / "held.lock")
    real_fstat, real_stat = os.fstat, os.stat

    def fstat(arg):
        info = real_fstat(arg)
        return _no_inode(info) if unknown_side == "held" and arg == fd else info

    def stat(path, *args, **kwargs):
        info = real_stat(path, *args, **kwargs)
        return _no_inode(info) if unknown_side == "named" and path == lock else info

    try:
        monkeypatch.setattr(os, "fstat", fstat)
        monkeypatch.setattr(os, "stat", stat)
        _atomic._require_sidecar_still_named(fd, lock)
    finally:
        os.close(fd)
