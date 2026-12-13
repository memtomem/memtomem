"""A chunk rewrite reads the source its stored key names, or nothing (#3806).

``IndexEngine.rewrite_refusal`` checks that the stored key still resolves to
itself before a rewrite reads the source. A parent directory replaced by a
symlink after that check used to be followed by the pre-image read, so the
privacy preflight judged another file's bytes and held a file nobody asked
about. The read now walks the key one component at a time without following a
link where the platform can. Where it cannot, the key is opened by path and the
open descriptor is asked which file it holds before anything is read off it.
Either way a read that cannot be bound to the key is refused before the
preflight sees anything.

Every surface test indexes both files clean, then gives the file behind the
link a credential no tool scanned: a preflight that judges it refuses and holds
it. The tests assert that nothing is refused by privacy and nothing is held,
under either key.
"""

from __future__ import annotations

import errno
import io
import os
import stat
import types
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from helpers import StubCtx
from memtomem.indexing import engine
from memtomem.server.context import AppContext
from memtomem.server.tools.memory_crud import mem_delete, mem_edit
from memtomem.source_provenance import UnsupportedSourceError
from memtomem.storage.sqlite_helpers import norm_path
from memtomem.tools import memory_writer
from memtomem.web.app import create_app
from memtomem.web.routes._errors import INDEX_BLOCKED
from memtomem.web.deps import require_configured
from test_pre_image_bounded_read import _release_a_blocked_reader

_NOTE = "## Plans\n\nprivate falcon roadmap\n\n## Later\n\nsecond falcon item\n"
_SECRET = "\n## Keys\n\naws " + "AKIA" + "IOSFODNN7EXAMPLE" + "\n"
_REFUSED = "could not verify that the path still names the indexed source"
# Read once: a test that forces the fallback changes the module flag.
_CAN_WALK = getattr(memory_writer, "_WALKS", True)
_OPS = ("mcp_edit", "mcp_delete", "web_edit", "web_delete")
needs_symlinks = pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
needs_walk = pytest.mark.skipif(not _CAN_WALK, reason="this platform reads by path, not by walk")
# Each reader the platform has: the walk only where it exists, so the fallback
# is never run twice under the walk's name.
BOTH_READERS = pytest.mark.parametrize(
    "walks", [pytest.param(True, id="walk", marks=needs_walk), pytest.param(False, id="fallback")]
)


def _project(base: Path, name: str) -> Path:
    root = base / name
    (root / ".git").mkdir(parents=True)
    local = root / ".memtomem" / "memories.local"
    local.mkdir(parents=True)
    return local.resolve()


def _holds(comp) -> dict[str, str]:
    rows = comp.storage._get_db().execute("SELECT source_file, reason FROM held_sources")
    return {row[0]: row[1] for row in rows.fetchall()}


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


class _Race:
    """Two same-named notes in two projects, and the swap of one's directory for a link."""

    def __init__(self, tmp_path: Path) -> None:
        a_local = _project(tmp_path, "a")
        b_local = _project(tmp_path, "b")
        self.locals = [a_local, b_local]
        self.topic = a_local / "topic"
        self.topic.mkdir()
        self.aside = a_local / "topic-real"
        self.other_dir = b_local / "topic"
        self.other_dir.mkdir()
        self.note = self.topic / "note.md"
        self.other = self.other_dir / "note.md"
        self.note_key = Path(norm_path(self.note))
        self.swaps = 0
        self.put_backs = 0

    def swap(self) -> None:
        """Put a link to the other project's directory where the note's directory was."""
        self.topic.rename(self.aside)
        self.topic.symlink_to(self.other_dir, target_is_directory=True)
        self.swaps += 1

    def put_back(self) -> None:
        self.topic.unlink()
        self.aside.rename(self.topic)
        self.put_backs += 1


async def _setup(comp, tmp_path: Path, monkeypatch) -> tuple[_Race, str]:
    race = _Race(tmp_path)
    comp.config.indexing.project_memory_dirs = race.locals
    monkeypatch.chdir(race.locals[0].parent.parent)
    for path in (race.note, race.other):
        path.write_text(_NOTE, encoding="utf-8")
        stats = await comp.index_engine.index_file(path)
        assert stats.indexed_chunks, stats
    with race.other.open("a", encoding="utf-8") as fh:
        fh.write(_SECRET)
    rows = await comp.storage.list_chunks_by_source(race.note, limit=None)
    chunk_id = next(str(c.id) for c in rows if "roadmap" in c.content)

    real_refusal = comp.index_engine.rewrite_refusal

    async def refusal_then_swap(*args, **kwargs):
        answer = await real_refusal(*args, **kwargs)
        race.swap()
        return answer

    monkeypatch.setattr(comp.index_engine, "rewrite_refusal", refusal_then_swap)
    return race, chunk_id


async def _rewrite(comp, op: str, chunk_id: str) -> str:
    """The refusal text the surface answered with."""
    if op.startswith("mcp_"):
        ctx = StubCtx(AppContext.from_components(comp))
        if op == "mcp_edit":
            return await mem_edit(chunk_id=chunk_id, new_content="revised", ctx=ctx)
        return await mem_delete(chunk_id=chunk_id, ctx=ctx)
    async with _web_client(comp) as client:
        if op == "web_edit":
            resp = await client.patch(f"/api/chunks/{chunk_id}", json={"new_content": "revised"})
        else:
            resp = await client.delete(f"/api/chunks/{chunk_id}")
    assert resp.status_code == 409, resp.text
    # The shape ``index_blocked_http`` gives every rewrite refusal, as
    # ``rewrite_refusal``'s own refusals answer.
    detail = resp.json()["detail"]
    assert detail["detail"] == INDEX_BLOCKED, detail
    assert detail["written"] is False, detail
    return detail["message"]


async def _note_rows(comp, race: _Race) -> list[tuple[str, str]]:
    """The note's rows by its stored key, never by resolving the path, which a link redirects."""
    rows = await comp.storage.list_chunks_by_source(race.note_key, limit=None, as_stored=True)
    return sorted((str(c.id), c.content) for c in rows)


async def _assert_refused_untouched(
    comp, race: _Race, text: str, note_rows: list[tuple[str, str]]
) -> None:
    assert _REFUSED in text, text
    assert _holds(comp) == {}
    # Read through the real directory: the link may still be in place.
    real_note = (race.aside if race.aside.exists() else race.topic) / "note.md"
    assert real_note.read_text(encoding="utf-8") == _NOTE
    assert race.other.read_text(encoding="utf-8") == _NOTE + _SECRET
    assert note_rows
    assert await _note_rows(comp, race) == note_rows


@pytest.mark.asyncio
@needs_symlinks
@BOTH_READERS
@pytest.mark.parametrize("op", _OPS)
async def test_a_directory_relinked_after_the_check_is_refused_unread(
    bm25_only_components, tmp_path: Path, monkeypatch, op: str, walks: bool
) -> None:
    comp, _ = bm25_only_components
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    race, chunk_id = await _setup(comp, tmp_path, monkeypatch)
    note_rows = await _note_rows(comp, race)

    text = await _rewrite(comp, op, chunk_id)

    assert race.swaps == 1
    await _assert_refused_untouched(comp, race, text, note_rows)


@pytest.mark.asyncio
@needs_symlinks
@BOTH_READERS
@pytest.mark.parametrize("op", _OPS)
async def test_a_link_taken_away_before_the_resolution_is_still_refused(
    bm25_only_components, tmp_path: Path, monkeypatch, op: str, walks: bool
) -> None:
    """The link stands only while the source is opened, and is gone before any check after it.

    The walk refuses it at the open, so nothing after the open runs. Read by
    path, the directory is put back before the descriptor is asked which file it
    holds, as it would be before any later lookup of the path: the descriptor
    still holds the link's target, and the read is refused.
    """
    comp, _ = bm25_only_components
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    race, chunk_id = await _setup(comp, tmp_path, monkeypatch)
    note_rows = await _note_rows(comp, race)

    def put_back_first(real):
        def call(*args, **kwargs):
            if race.put_backs == 0 and race.topic.is_symlink():
                race.put_back()
            return real(*args, **kwargs)

        return call

    for name in ("resolve_path", "_descriptor_path"):
        monkeypatch.setattr(memory_writer, name, put_back_first(getattr(memory_writer, name)))

    text = await _rewrite(comp, op, chunk_id)

    assert race.swaps == 1
    # The walk refuses at the open; the read by path got as far as the check.
    assert race.put_backs == (0 if walks else 1)
    await _assert_refused_untouched(comp, race, text, note_rows)


# ---------------------------------------------------------------------------
# The reader itself
# ---------------------------------------------------------------------------


def _key(path: Path) -> Path:
    return Path(norm_path(path))


def test_a_plain_read_gives_bytes_identity_and_the_key(tmp_path: Path) -> None:
    note = tmp_path / "d" / "note.md"
    note.parent.mkdir()
    note.write_bytes(b"one\r\ntwo\n")
    key = _key(note)

    pre, source_path = memory_writer.read_bound_pre_image(key)

    info = os.stat(note)
    assert pre.data == b"one\r\ntwo\n"
    # ``None`` where the filesystem reports no inode, as ``read_pre_image`` gives it.
    expected = None if info.st_ino == 0 else (info.st_dev, info.st_ino)
    assert pre.identity == expected
    assert str(source_path) == str(key)


def test_read_by_handle_refuses_a_descriptor_holding_another_file(
    tmp_path: Path, monkeypatch
) -> None:
    """Off the walk, the open descriptor's own path must name the key."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    other = _key(tmp_path) / "other.md"
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda fd: str(other))

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(_key(note))


def test_read_by_handle_refuses_a_name_differing_only_in_case(tmp_path: Path, monkeypatch) -> None:
    """A case-sensitive directory can hold both names: case is never folded away."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    key = _key(note)
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda fd: str(key.parent / "NOTE.md"))

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


def test_read_by_handle_takes_the_extended_length_prefix_off_either_side(
    tmp_path: Path, monkeypatch
) -> None:
    """A handle reported with the extended-length prefix names the same file as the key."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    key = _key(note)
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda fd: "\\\\?\\" + str(key))

    pre, _ = memory_writer.read_bound_pre_image(key)

    assert pre.data == b"x\n"


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("\\\\?\\C:\\notes\\a.md", "C:\\notes\\a.md", True),
        ("C:\\notes\\a.md", "\\\\?\\C:\\notes\\a.md", True),
        ("\\\\?\\UNC\\srv\\share\\a.md", "\\\\srv\\share\\a.md", True),
        ("\\\\srv\\share\\a.md", "\\\\?\\UNC\\srv\\share\\a.md", True),
        ("C:\\Notes\\a.md", "C:\\notes\\a.md", False),
        ("\\\\?\\UNC\\srv\\share\\a.md", "\\\\?\\C:\\srv\\share\\a.md", False),
    ],
)
def test_path_form_compares_windows_shapes(left: str, right: str, same: bool) -> None:
    """Written as strings, so every platform checks the Windows shapes."""
    assert (memory_writer._path_form(left) == memory_writer._path_form(right)) is same


def test_read_by_handle_refuses_when_the_descriptor_cannot_be_named(
    tmp_path: Path, monkeypatch
) -> None:
    """Where the platform cannot say which file it opened, nothing binds the read."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    monkeypatch.setattr(memory_writer, "_descriptor_path", lambda fd: None)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(_key(note))


def test_read_by_handle_never_looks_the_path_up_again(tmp_path: Path, monkeypatch) -> None:
    """A second lookup can be answered by a directory put back in between: none is made."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    key = _key(note)

    def no_lookup(*_a, **_k):
        raise AssertionError("the path was looked up again")

    monkeypatch.setattr(memory_writer, "resolve_path", no_lookup)

    pre, source_path = memory_writer.read_bound_pre_image(key)

    assert pre.data == b"x\n"
    assert source_path == key


def test_a_key_that_is_not_absolute_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    Path("note.md").write_bytes(b"x\n")

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(Path("note.md"))


@BOTH_READERS
@pytest.mark.parametrize("missing", ["leaf", "parent"])
def test_a_missing_source_is_not_found(tmp_path: Path, monkeypatch, walks, missing) -> None:
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    key = _key(tmp_path) / "d" / "note.md"
    if missing == "leaf":
        key.parent.mkdir()

    with pytest.raises(FileNotFoundError):
        memory_writer.read_bound_pre_image(key)


@needs_symlinks
@BOTH_READERS
@pytest.mark.parametrize("where", ["leaf", "parent"])
def test_a_link_on_the_key_is_refused(tmp_path: Path, monkeypatch, walks, where) -> None:
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "note.md").write_text("other\n", encoding="utf-8")
    key = _key(tmp_path) / "d" / "note.md"
    if where == "leaf":
        key.parent.mkdir()
        key.symlink_to(elsewhere / "note.md")
    else:
        key.parent.symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


@pytest.mark.skipif(
    os.name == "nt", reason="Windows answers a file on the path as a missing path (ENOENT)"
)
@BOTH_READERS
def test_a_file_where_a_directory_was_is_refused(tmp_path: Path, monkeypatch, walks) -> None:
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    key = _key(tmp_path) / "d" / "note.md"
    key.parent.write_text("not a directory\n", encoding="utf-8")

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


@pytest.mark.skipif(
    os.name == "nt", reason="Windows answers a directory at the key with EACCES (unchanged)"
)
@BOTH_READERS
def test_a_directory_where_the_file_was_is_refused(tmp_path: Path, monkeypatch, walks) -> None:
    """#3995: a directory put at the stored key is a path that changed, not an ``OSError``."""
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    key = _key(tmp_path) / "d" / "note.md"
    key.mkdir(parents=True)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


def _dir_link_or_skip(link: Path, target: Path) -> None:
    """A directory symlink, or a skip where the runner may not make one (Windows without privilege).

    Not a blanket Windows skip: a runner that can make links runs the test,
    so the platform's own answer is what the refusal is checked against.
    """
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"cannot create symlink: {exc}")


@BOTH_READERS
def test_a_link_loop_on_the_path_is_refused(tmp_path: Path, monkeypatch, walks) -> None:
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    key = _key(tmp_path) / "d" / "note.md"
    _dir_link_or_skip(key.parent, key.parent)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


def _windows_open_answers_einval(monkeypatch) -> None:
    """The read by path as Windows answers a link loop: ``EINVAL``, not ``ELOOP``."""
    monkeypatch.setattr(memory_writer, "_WALKS", False, raising=False)
    monkeypatch.setattr(memory_writer, "sys", types.SimpleNamespace(platform="win32"))

    def einval(*_a, **_k):
        raise OSError(errno.EINVAL, "The parameter is incorrect")

    monkeypatch.setattr(memory_writer, "open", einval, raising=False)


def test_a_windows_einval_through_a_link_is_refused(tmp_path: Path, monkeypatch) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    key = _key(tmp_path) / "d" / "note.md"
    _dir_link_or_skip(key.parent, elsewhere)
    _windows_open_answers_einval(monkeypatch)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


def test_a_windows_einval_through_a_junction_is_refused(tmp_path: Path, monkeypatch) -> None:
    """A directory junction is a reparse point ``islink`` does not report."""
    key = _key(tmp_path) / "d" / "note.md"
    key.parent.mkdir()
    real_isjunction = os.path.isjunction
    monkeypatch.setattr(
        os.path, "isjunction", lambda p: Path(p) == key.parent or real_isjunction(p)
    )
    _windows_open_answers_einval(monkeypatch)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


def test_a_windows_einval_with_no_link_is_raised_as_it_came(tmp_path: Path, monkeypatch) -> None:
    """``EINVAL`` has other causes there: without a link on the path it is not a path change."""
    key = _key(tmp_path) / "d" / "note.md"
    key.parent.mkdir()
    _windows_open_answers_einval(monkeypatch)

    with pytest.raises(OSError) as raised:
        memory_writer.read_bound_pre_image(key)

    assert raised.value.errno == errno.EINVAL
    assert not isinstance(raised.value, memory_writer.SourcePathChangedError)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX")
@BOTH_READERS
def test_a_pipe_keeps_its_refusal_without_waiting(tmp_path: Path, monkeypatch, walks) -> None:
    """A reader that lost ``O_NONBLOCK`` is released by a writer and fails on the rescue."""
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    pipe = _key(tmp_path) / "pipe.md"
    os.mkfifo(pipe)

    with _release_a_blocked_reader(pipe) as rescues:
        with pytest.raises(UnsupportedSourceError):
            memory_writer.read_bound_pre_image(pipe)

    assert rescues == []


@BOTH_READERS
def test_an_oversized_source_keeps_its_refusal(tmp_path: Path, monkeypatch, walks) -> None:
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    big = _key(tmp_path) / "big.md"
    big.write_bytes(b"x" * 11)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 10)

    with pytest.raises(UnsupportedSourceError) as raised:
        memory_writer.read_bound_pre_image(big)

    assert not isinstance(raised.value, memory_writer.SourcePathChangedError)


@needs_symlinks
@BOTH_READERS
def test_an_oversized_file_behind_a_link_is_not_described(
    tmp_path: Path, monkeypatch, walks
) -> None:
    """The refusal of a file the key does not name is the path refusal, not its size."""
    monkeypatch.setattr(memory_writer, "_WALKS", walks, raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "note.md").write_bytes(b"x" * 11)
    key = _key(tmp_path) / "d" / "note.md"
    key.parent.symlink_to(elsewhere, target_is_directory=True)
    monkeypatch.setattr(engine, "_MAX_INDEX_FILE_BYTES", 10)

    with pytest.raises(memory_writer.SourcePathChangedError):
        memory_writer.read_bound_pre_image(key)


@needs_walk
def test_a_link_put_in_after_a_walked_read_is_refused(tmp_path: Path) -> None:
    """The walk's resolution after the read, the path judged under, must still name the key."""
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    elsewhere = tmp_path / "elsewhere.md"
    elsewhere.write_text("y\n", encoding="utf-8")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(memory_writer, "resolve_path", lambda path: elsewhere.resolve())
        with pytest.raises(memory_writer.SourcePathChangedError):
            memory_writer.read_bound_pre_image(_key(note))


@needs_walk
def test_a_resolution_that_fails_after_a_walked_read_gives_the_key(
    tmp_path: Path, monkeypatch
) -> None:
    """The walk proved every component, so the key itself is the path judged under."""
    note = tmp_path / "note.md"
    note.write_bytes(b"x\n")
    key = _key(note)

    def fails(path):
        raise OSError(errno.EIO, "resolution failed")

    monkeypatch.setattr(memory_writer, "resolve_path", fails)

    pre, source_path = memory_writer.read_bound_pre_image(key)

    assert pre.data == b"x\n"
    assert source_path == key


@needs_walk
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes")
def test_a_note_under_a_search_only_directory_reads(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    inner = locked / "inner"
    inner.mkdir(parents=True)
    note = inner / "note.md"
    note.write_bytes(b"x\n")
    key = _key(note)
    locked.chmod(stat.S_IXUSR)
    try:
        pre, _ = memory_writer.read_bound_pre_image(key)
    finally:
        locked.chmod(stat.S_IRWXU)
    assert pre.data == b"x\n"


@needs_walk
def test_short_reads_still_give_the_whole_file(tmp_path: Path, monkeypatch) -> None:
    """A read system call may return short of EOF; the pre-image is still the whole file."""
    note = tmp_path / "note.md"
    body = b"0123456789" * 7
    note.write_bytes(body)
    calls: list[int] = []

    class ShortReads(io.FileIO):
        """Every system call returns at most 3 bytes, whichever entry point asks."""

        def readinto(self, buffer):
            calls.append(len(buffer))
            return super().readinto(memoryview(buffer)[:3])

        def read(self, size=-1):
            calls.append(size)
            return super().read(3 if size is None or size < 0 else min(size, 3))

    # The module's own ``io`` only, not the interpreter's.
    shim = types.SimpleNamespace(**{**vars(io), "FileIO": ShortReads})
    monkeypatch.setattr(memory_writer, "io", shim)

    pre, _ = memory_writer.read_bound_pre_image(_key(note))

    assert pre.data == body
    assert len(calls) > 1
