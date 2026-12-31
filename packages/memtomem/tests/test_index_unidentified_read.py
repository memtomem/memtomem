"""An index read stays on the file it judged where the filesystem reports no inode (#4206).

``_read_regular_descriptor`` compares the opened descriptor with the ``stat`` taken
before the exclusion check by ``os.path.samestat``. A filesystem that answers
``st_ino == 0`` (some FUSE and SMB mounts) makes that ``st_dev == st_dev``: two
different files on one device compare equal, so a link that is in place only while
the file is opened was read as the file itself. The pass then stored the other
file's text under this source, or removed this source's rows when the other file
was empty.

Inode 0 is injected: ``Path.stat`` as ``_index_file`` calls it and ``os.fstat`` as
``_read_regular_descriptor`` calls it answer ``st_ino == 0``. The swaps are made
*inside* the ``os.open`` call, so a check that resolves the path before and after
the open (``memory_writer._open_same_file``) does not see them; holding the link
across the whole read would let that check pass these tests.
"""

from __future__ import annotations

import errno
import os
import stat as stat_module
import sys
import unicodedata
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import memtomem.indexing.engine as engine_mod
import memtomem.tools.memory_writer as writer_mod
from memtomem.indexing.engine import SourceRelinkedError
from memtomem.storage.source_holds import RELINKED_HOLD
from memtomem.storage.sqlite_helpers import norm_path
from test_index_relinked_midflight import _A, _B, _contents_under, _reason_under, _temporary_link

_SOURCE_MISSING = "source_missing"


def _vectors(texts, **_):
    return [[0.1] * 1024 for _ in texts]


@pytest.fixture
def engine(components):
    """A real store with a stub embedder of positive dimension (receipts need vectors)."""
    embedder = AsyncMock()
    embedder.embed_texts = AsyncMock(side_effect=_vectors)
    embedder.dimension = 1024
    components.index_engine._embedder = embedder
    return components.index_engine


class _NoInode:
    """A ``stat`` result of a filesystem that does not report inodes."""

    st_ino = 0

    def __init__(self, info: os.stat_result) -> None:
        self._info = info

    def __getattr__(self, name: str) -> object:
        return getattr(self._info, name)


def _inodeless(monkeypatch, path: Path, *, zero: bool = True, before=None, after=None):
    """Make the pass's read of ``path`` run on a filesystem with no inode numbers.

    ``before`` runs once ahead of the pass's locked ``stat`` of ``path``, ``after``
    once as it returns. ``path`` is compared by its resolution, which is what
    ``index_file`` hands ``_index_file``. ``zero=False`` keeps the real inodes and
    only runs the hooks. Returns a function that switches all of it off.
    """
    judged = Path(os.path.realpath(path))
    real_stat = Path.stat
    real_fstat = os.fstat
    fired: list[bool] = []
    on = [True]

    def stat(self, *args, **kwargs):
        if not on[0] or self != judged or sys._getframe(1).f_code.co_name != "_index_file":
            return real_stat(self, *args, **kwargs)
        first = not fired
        fired.append(True)
        if first and before is not None:
            before()
        info = real_stat(self, *args, **kwargs)
        if first and after is not None:
            after()
        return _NoInode(info) if zero else info

    def fstat(fd):
        info = real_fstat(fd)
        if on[0] and sys._getframe(1).f_code.co_name == "_read_regular_descriptor":
            return _NoInode(info)
        return info

    monkeypatch.setattr(Path, "stat", stat)
    if zero:
        monkeypatch.setattr(os, "fstat", fstat)

    def stop() -> None:
        on[0] = False

    return stop


def _link_inside_open(
    monkeypatch, swap: Path, target: Path, *, opened: Path, component: str
) -> list[str]:
    """Put a link at ``swap`` for the duration of one ``os.open``, and only that.

    ``opened`` is the path an open by path is given; ``component`` is the name a
    walk by descriptor opens under a directory descriptor. Every argument is
    forwarded, ``dir_fd`` included. Returns the opens it injected into.
    """
    calls: list[str] = []
    real_open = os.open
    opened_str = str(Path(os.path.realpath(opened)))

    def opener(path, *args, **kwargs):
        name = os.fsdecode(path)
        hit = name == component if kwargs.get("dir_fd") is not None else name == opened_str
        if not hit or calls:
            return real_open(path, *args, **kwargs)
        calls.append(name)
        with _temporary_link(swap, target):
            return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", opener)
    return calls


async def _indexed(engine, path: Path, text: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    stats = await engine.index_file(path)
    assert not stats.errors, stats.errors
    assert stats.indexed_chunks > 0


def _can_name_descriptors(tmp_path: Path) -> bool:
    probe = tmp_path / "probe"
    probe.write_bytes(b"x")
    descriptor = os.open(probe, os.O_RDONLY)
    try:
        return writer_mod._descriptor_path(descriptor) is not None
    finally:
        os.close(descriptor)


@pytest.fixture(params=["walk", "descriptor-path"])
def binding(request, monkeypatch, tmp_path):
    """The two ways an open is bound to a path: by walk, or by the descriptor's own name."""
    if request.param == "descriptor-path":
        if not _can_name_descriptors(tmp_path):
            pytest.skip("this platform cannot name an open descriptor")
        monkeypatch.setattr(writer_mod, "_WALKS", False)
    elif not writer_mod._WALKS:
        pytest.skip("this platform does not walk by descriptor")
    return request.param


# ---- the swap inside the open ----------------------------------------------------


def _prepare_link_swap(
    base: Path, where: str, target_text: str, *, initial_text: str | None = None
) -> tuple[Path, Path, Path, Path, str]:
    """Create source ``a`` and target ``b`` plus ``(swap, target, component)`` for ``_link_inside_open``."""
    if where == "leaf":
        a, b = base / "a.md", base / "b.md"
        b.write_text(target_text, encoding="utf-8")
        if initial_text is not None:
            a.write_text(initial_text, encoding="utf-8")
        return a, b, a, b, "a.md"
    a = base / "sub" / "a.md"
    other = base / "other"
    other.mkdir()
    (other / "a.md").write_text(target_text, encoding="utf-8")
    b = other / "a.md"
    if initial_text is not None:
        a.parent.mkdir(exist_ok=True)
        a.write_text(initial_text, encoding="utf-8")
    return a, b, a.parent, other, "sub"


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("target_text", [_B, ""], ids=["other-text", "empty-target"])
@pytest.mark.parametrize("where", ["leaf", "parent"])
async def test_link_only_inside_the_open_is_refused(
    components, engine, memory_dir, monkeypatch, binding, where, target_text
):
    storage = components.storage
    a, b, swap, target, component = _prepare_link_swap(memory_dir, where, target_text)
    await _indexed(engine, a, _A)
    engine._config.exclude_patterns = [f"**/{b.parent.name}/{b.name}"]
    assert engine.is_excluded(b)
    key, b_key = norm_path(a), norm_path(b)
    before = _contents_under(storage, key)
    assert before
    _inodeless(monkeypatch, a)
    injected = _link_inside_open(monkeypatch, swap, target, opened=a, component=component)

    # ``lock_held``: Windows cannot rename a parent with the sidecar lock open in it.
    with pytest.raises(SourceRelinkedError):
        await engine.index_file(a, force=True, lock_held=True)

    assert len(injected) == 1
    assert not swap.is_symlink()
    assert _contents_under(storage, key) == before
    assert _contents_under(storage, b_key) == []
    assert _reason_under(storage, key) is None


async def test_a_descriptor_that_names_another_file_is_refused(
    components, engine, memory_dir, monkeypatch
):
    """The descriptor-path binding without a link: what the descriptor says it holds decides."""
    a, b = memory_dir / "a.md", memory_dir / "b.md"
    b.write_text("", encoding="utf-8")
    await _indexed(engine, a, _A)
    before = _contents_under(components.storage, norm_path(a))
    _inodeless(monkeypatch, a)
    monkeypatch.setattr(writer_mod, "_WALKS", False)
    monkeypatch.setattr(writer_mod, "_descriptor_path", lambda fd: str(b))

    with pytest.raises(SourceRelinkedError):
        await engine.index_file(a, force=True)

    assert _contents_under(components.storage, norm_path(a)) == before


async def test_a_descriptor_that_cannot_be_named_reads_unbound(
    components, engine, memory_dir, monkeypatch
):
    """The stated limit: with neither a walk nor a name, the read is the one by path (as before)."""
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    a.write_text(_A.replace("falcon", "kestrel"), encoding="utf-8")
    _inodeless(monkeypatch, a)
    monkeypatch.setattr(writer_mod, "_WALKS", False)
    monkeypatch.setattr(writer_mod, "_descriptor_path", lambda fd: None)

    stats = await engine.index_file(a, force=True)

    assert not stats.errors
    assert any("kestrel" in text for text in _contents_under(components.storage, norm_path(a)))


# ---- what the binding must not change ----------------------------------------------


@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize("collision", [False, True])
async def test_folded_nfd_read_without_an_inode(
    components, engine, memory_dir, monkeypatch, collision
):
    nfc = memory_dir / "café.md"
    nfd = memory_dir / unicodedata.normalize("NFD", nfc.name)
    nfd.write_text(_A, encoding="utf-8")
    if nfc.exists():
        pytest.skip("volume folds Unicode forms")
    key = norm_path(nfd)
    assert key == str(nfc.resolve())
    _inodeless(monkeypatch, nfd)
    if collision:
        nfc.write_text(_B, encoding="utf-8")
        lstat = os.lstat

        def inodeless_lstat(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            return _NoInode(info) if path == key else info

        monkeypatch.setattr(os, "lstat", inodeless_lstat)
        with pytest.raises(SourceRelinkedError):
            await engine.index_file(nfd)
        assert not _contents_under(components.storage, key)
    else:
        stats = await engine.index_file(nfd)
        assert not stats.errors
        assert _contents_under(components.storage, key)


async def test_a_plain_source_is_indexed_without_inodes(
    components, engine, memory_dir, monkeypatch
):
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    a.write_text(_A.replace("falcon", "kestrel"), encoding="utf-8")
    _inodeless(monkeypatch, a)

    stats = await engine.index_file(a, force=True)

    assert not stats.errors
    assert any("kestrel" in text for text in _contents_under(components.storage, norm_path(a)))


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("where", ["leaf", "parent"])
async def test_a_link_in_place_when_judged_is_indexed_through(
    components, engine, memory_dir, monkeypatch, where
):
    """A link that is there from the pass's first ``stat`` is the file it points at, as without the fix.

    It appears after ``index_file`` resolved the path and before the locked
    ``stat``, so the pass judges and reads the target under the resolution it
    took: walking the link's own spelling would refuse it.
    """
    storage = components.storage
    if where == "leaf":
        a, b = memory_dir / "a.md", memory_dir / "b.md"
        b.write_text(_B, encoding="utf-8")
        a.write_text(_A, encoding="utf-8")
        relink = lambda: (a.unlink(), a.symlink_to(b))  # noqa: E731
    else:
        a = memory_dir / "sub" / "a.md"
        a.parent.mkdir()
        a.write_text(_A, encoding="utf-8")
        other = memory_dir / "other"
        other.mkdir()
        b = other / "a.md"
        b.write_text(_B, encoding="utf-8")
        aside = memory_dir / "sub.aside"

        def relink():
            a.parent.rename(aside)
            a.parent.symlink_to(other, target_is_directory=True)

    a_key = norm_path(a)  # taken before the link is in place: the source's own name
    _inodeless(monkeypatch, a, before=relink)

    stats = await engine.index_file(a, force=True, lock_held=True)

    assert not stats.errors
    assert any("heron" in text for text in _contents_under(storage, norm_path(b)))
    assert _contents_under(storage, a_key) == []


@pytest.mark.requires_symlinks
async def test_a_path_that_names_a_missing_file_only_while_judged_is_not_held(
    components, engine, memory_dir, monkeypatch
):
    """The guard's resolution lands on a missing file and the path is restored before the open.

    Opening the judged path would find nothing there, and an absence hold on the
    live source is what that must not become: the path moved, which is a relink.
    """
    storage = components.storage
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    key = norm_path(a)
    before = _contents_under(storage, key)
    _inodeless(monkeypatch, a)
    real_resolve = engine_mod.resolve_path
    fired: list[bool] = []

    def resolve(path, *args, **kwargs):
        if Path(path) == a and not fired and sys._getframe(1).f_code.co_name == "_index_file":
            fired.append(True)
            with _temporary_link(a, memory_dir / "gone.md"):
                return real_resolve(path, *args, **kwargs)
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(engine_mod, "resolve_path", resolve)

    with pytest.raises(SourceRelinkedError):
        await engine.index_file(a, force=True)

    assert fired
    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) is None


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("target", ["directory", "unreadable"])
async def test_a_path_that_names_something_unreadable_only_while_judged_is_not_held(
    components, engine, memory_dir, monkeypatch, target
):
    storage = components.storage
    a, other = memory_dir / "a.md", memory_dir / "other.md"
    await _indexed(engine, a, _A)
    if target == "directory":
        other.mkdir()
    else:
        if sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            pytest.skip("a mode of 0 does not stop this user")
        other.write_text(_B, encoding="utf-8")
        other.chmod(0)
    key = norm_path(a)
    before = _contents_under(storage, key)
    _inodeless(monkeypatch, a)
    real_resolve = engine_mod.resolve_path
    fired: list[bool] = []

    def resolve(path, *args, **kwargs):
        if Path(path) == a and not fired and sys._getframe(1).f_code.co_name == "_index_file":
            fired.append(True)
            with _temporary_link(a, other):
                return real_resolve(path, *args, **kwargs)
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(engine_mod, "resolve_path", resolve)
    try:
        with pytest.raises(SourceRelinkedError):
            await engine.index_file(a, force=True)
    finally:
        if target == "unreadable":
            other.chmod(0o644)

    assert fired
    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) is None


def _judged_under_another_case(monkeypatch, a: Path) -> Path:
    """The guard's one resolution of ``a`` lands on ``A.md`` beside it, as a swap would.

    On a case-sensitive Windows directory ``a.md`` and ``A.md`` are two files,
    but ``PureWindowsPath`` equality says they are one (#4251). Returns ``A.md``.
    """
    judged = Path(os.path.realpath(a)).with_name("A.md")
    real_resolve = engine_mod.resolve_path
    fired: list[bool] = []

    def resolve(path, *args, **kwargs):
        if Path(path) == a and not fired and sys._getframe(1).f_code.co_name == "_index_file":
            fired.append(True)
            return judged
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(engine_mod, "resolve_path", resolve)
    return judged


async def test_a_failed_bound_open_under_another_case_is_a_relink_not_a_hold(
    components, engine, memory_dir, monkeypatch
):
    """``A.md`` is absent when the bound open runs: that names the judged path, not the live source."""
    storage = components.storage
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    key = norm_path(a)
    before = _contents_under(storage, key)
    _inodeless(monkeypatch, a)
    judged = _judged_under_another_case(monkeypatch, a)

    def missing(path):
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    monkeypatch.setattr(engine_mod, "open_bound_descriptor", missing)

    with pytest.raises(SourceRelinkedError):
        await engine.index_file(a, force=True)

    assert judged.name == "A.md"
    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) is None


async def test_a_bound_read_under_another_case_is_not_stored_for_the_source(
    components, engine, memory_dir, monkeypatch
):
    """An empty ``A.md`` is read through the bound open: its text must not replace ``a.md``'s."""
    storage = components.storage
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    key = norm_path(a)
    before = _contents_under(storage, key)
    empty_sibling = memory_dir / "sibling.md"
    empty_sibling.write_bytes(b"")
    _inodeless(monkeypatch, a)
    _judged_under_another_case(monkeypatch, a)
    monkeypatch.setattr(
        engine_mod, "open_bound_descriptor", lambda path: os.open(empty_sibling, os.O_RDONLY)
    )

    with pytest.raises(SourceRelinkedError):
        await engine.index_file(a, force=True)

    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) is None


async def _replace_parent_by_a_file(engine, memory_dir: Path, monkeypatch, *, zero: bool):
    """Index ``sub/a.md``; then ``sub`` becomes a regular file as the pass's ``stat`` returns."""
    a = memory_dir / "sub" / "a.md"
    await _indexed(engine, a, _A)

    def swap() -> None:
        a.parent.rename(memory_dir / "sub.aside")
        a.parent.write_text("not a directory", encoding="utf-8")

    return a, _inodeless(monkeypatch, a, zero=zero, after=swap)


async def test_a_parent_replaced_by_a_file_is_held_by_the_next_pass_as_with_inodes(
    components, engine, memory_dir, monkeypatch
):
    """Without inodes the swap is refused as a relink (POSIX), and the pass after it holds the source."""
    storage = components.storage
    a, stop = await _replace_parent_by_a_file(engine, memory_dir, monkeypatch, zero=True)
    key = norm_path(a)
    before = _contents_under(storage, key)

    if sys.platform == "win32":
        # Windows answers ENOENT for a file where a directory should be, and the bound
        # path still matches: the absence is taken at once, as with inodes.
        await engine.index_file(a, force=True, lock_held=True)
    else:
        with pytest.raises(SourceRelinkedError):
            await engine.index_file(a, force=True, lock_held=True)
        assert _contents_under(storage, key) == before
        assert _reason_under(storage, key) is None
        stop()
        await engine.index_file(a, force=True, lock_held=True)

    assert (_reason_under(storage, key), _contents_under(storage, key)) == (
        _SOURCE_MISSING,
        before,
    )


async def test_the_same_swap_with_inodes_gives_the_same_hold(
    components, engine, memory_dir, monkeypatch
):
    storage = components.storage
    a, _ = await _replace_parent_by_a_file(engine, memory_dir, monkeypatch, zero=False)
    key = norm_path(a)
    before = _contents_under(storage, key)

    await engine.index_file(a, force=True, lock_held=True)

    assert (_reason_under(storage, key), _contents_under(storage, key)) == (
        _SOURCE_MISSING,
        before,
    )


# ---- the comparison that stays ------------------------------------------------------


def _fstat_answering(monkeypatch, descriptor: int, **fields) -> None:
    """Answer ``os.fstat`` of ``descriptor`` (only) with a regular file carrying ``fields``."""
    info = SimpleNamespace(st_mode=stat_module.S_IFREG | 0o644, st_size=1, **fields)
    real_fstat = os.fstat
    monkeypatch.setattr(os, "fstat", lambda fd: info if fd == descriptor else real_fstat(fd))


@pytest.mark.parametrize(
    ("expected", "opened", "refused"),
    [
        pytest.param((7, 0), (7, 0), False, id="same-device-no-inode"),
        pytest.param((7, 0), (8, 0), True, id="other-device-no-inode"),
        pytest.param((7, 5), (7, 0), True, id="inode-then-none"),
        pytest.param((7, 0), (7, 5), True, id="none-then-inode"),
    ],
)
def test_the_device_and_a_mixed_answer_are_still_compared(
    tmp_path, monkeypatch, expected, opened, refused
):
    path = tmp_path / "f"
    path.write_bytes(b"x")
    descriptor = os.open(path, os.O_RDONLY)
    try:
        _fstat_answering(monkeypatch, descriptor, st_dev=opened[0], st_ino=opened[1])
        want = SimpleNamespace(st_dev=expected[0], st_ino=expected[1])
        if refused:
            with pytest.raises(SourceRelinkedError):
                engine_mod._read_regular_descriptor(descriptor, expected=want)
        else:
            assert engine_mod._read_regular_descriptor(descriptor, expected=want)[0] == b"x"
    finally:
        os.close(descriptor)


@pytest.mark.parametrize(
    ("expected_dev", "opened", "refused"),
    [
        pytest.param(7, (7, 0), False, id="same-device-no-inode"),
        pytest.param(7, (8, 0), True, id="other-device-no-inode"),
        pytest.param(7, (7, 5), True, id="none-then-inode"),
    ],
)
def test_the_bound_read_compares_its_descriptor_with_the_stat(
    tmp_path, monkeypatch, expected_dev, opened, refused
):
    """The same comparison, reached through ``_read_source_bytes`` with ``bound_to``."""
    path = tmp_path / "f"
    path.write_bytes(b"x")
    key = Path(os.path.realpath(path))
    real_open = engine_mod.open_bound_descriptor
    opens = []

    def opening(bound: Path) -> int:
        descriptor = real_open(bound)
        opens.append(bound)
        _fstat_answering(monkeypatch, descriptor, st_dev=opened[0], st_ino=opened[1])
        return descriptor

    monkeypatch.setattr(engine_mod, "open_bound_descriptor", opening)
    want = SimpleNamespace(st_dev=expected_dev, st_ino=0)
    if refused:
        with pytest.raises(SourceRelinkedError):
            engine_mod._read_source_bytes(key, expected=want, bound_to=key)
    else:
        assert engine_mod._read_source_bytes(key, expected=want, bound_to=key) == b"x"
    assert opens == [key]


@pytest.mark.parametrize("bound", [True, False], ids=["bound", "by-path"])
def test_both_branches_of_the_read_keep_a_smaller_limit(tmp_path, monkeypatch, bound):
    path = tmp_path / "f"
    path.write_bytes(b"x" * 11)
    key = Path(os.path.realpath(path))
    how: dict = {}
    if bound:
        # No inode in the expected stat is what selects the bound open.
        monkeypatch.setattr(engine_mod.os.path, "samestat", lambda first, second: True)
        how = {"expected": SimpleNamespace(st_dev=7, st_ino=0), "bound_to": key}

    with pytest.raises(engine_mod._SourceTooLarge):
        engine_mod._read_source_bytes(key, limit=10, **how)
    assert engine_mod._read_source_bytes(key, limit=11, **how) == b"x" * 11


# ---- the primitive --------------------------------------------------------------------


@pytest.mark.requires_symlinks
def test_open_bound_descriptor_refuses_a_link_on_the_path(tmp_path, binding):
    real, other = tmp_path / "real", tmp_path / "other"
    real.mkdir()
    other.mkdir()
    (real / "f.md").write_text("one", encoding="utf-8")
    (other / "f.md").write_text("two", encoding="utf-8")
    key = Path(os.path.realpath(real)) / "f.md"

    descriptor = writer_mod.open_bound_descriptor(key)
    try:
        assert os.read(descriptor, 10) == b"one"
    finally:
        os.close(descriptor)

    aside = tmp_path / "real.aside"
    real.rename(aside)
    real.symlink_to(other, target_is_directory=True)
    with pytest.raises(writer_mod.SourcePathChangedError):
        os.close(writer_mod.open_bound_descriptor(key))


def test_open_bound_descriptor_leaves_a_missing_file_missing(tmp_path):
    with pytest.raises(FileNotFoundError):
        writer_mod.open_bound_descriptor(Path(os.path.realpath(tmp_path)) / "absent.md")


# ---- a close that fails during the walk (#4255) ---------------------------------------


class _DescriptorLedger:
    """``os`` as ``memory_writer`` sees it, recording every descriptor the walk opens.

    Entries are kept per open, not per number: a number freed by a close can come
    back from the next open. A close of a number no entry holds is recorded as
    foreign and not passed on: closing one descriptor twice shows up there, and
    the number may already belong to someone else. ``arm`` picks, at each
    open, the descriptor whose close is to fail; that close releases it and then
    raises ``EIO``, as Linux reports a close that failed after the descriptor was
    already gone.
    """

    def __init__(self, arm) -> None:
        self.opened: list[dict] = []
        self.held: dict[int, dict] = {}
        self.foreign: list[int] = []
        self.armed: int | None = None
        self.fired = False
        self._arm = arm

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        entry = {"fd": fd, "path": path, "closes": 0}
        self.opened.append(entry)
        self.held[fd] = entry
        if self.armed is None and not self.fired:
            self.armed = self._arm(path, flags, fd, dir_fd)
        return fd

    def close(self, fd):
        entry = self.held.pop(fd, None)
        if entry is None:
            self.foreign.append(fd)
            return
        entry["closes"] += 1
        os.close(fd)
        if fd == self.armed:
            self.armed, self.fired = None, True
            raise OSError(errno.EIO, "close failed")

    def __getattr__(self, name):
        return getattr(os, name)


def _walk_failing_a_close(monkeypatch, tmp_path, arm):
    leaf_dir = tmp_path / "a" / "b"
    leaf_dir.mkdir(parents=True)
    (leaf_dir / "f.md").write_text("x", encoding="utf-8")
    key = Path(os.path.realpath(leaf_dir)) / "f.md"
    ledger = _DescriptorLedger(arm)
    monkeypatch.setattr(writer_mod, "os", ledger)

    try:
        with pytest.raises(OSError) as raised:
            writer_mod._open_walked_leaf(key)

        assert raised.value.errno == errno.EIO
        assert ledger.fired
        assert ledger.foreign == []
        assert [(entry["path"], entry["closes"]) for entry in ledger.opened] == [
            (entry["path"], 1) for entry in ledger.opened
        ]
    finally:
        # What a regression left open is not left to the rest of the session.
        for fd in list(ledger.held):
            os.close(fd)
    return key, ledger


@pytest.mark.skipif(not writer_mod._WALKS, reason="the descriptor walk needs O_SEARCH/O_PATH")
def test_a_failed_parent_close_closes_the_child_and_not_the_parent_again(monkeypatch, tmp_path):
    def the_anchor(path, flags, fd, dir_fd):
        return fd if dir_fd is None else None

    key, ledger = _walk_failing_a_close(monkeypatch, tmp_path, the_anchor)

    # The walk stopped at the anchor's close, holding the anchor's first child.
    assert [entry["path"] for entry in ledger.opened] == [key.anchor, key.parent.parts[1]]


@pytest.mark.skipif(not writer_mod._WALKS, reason="the descriptor walk needs O_SEARCH/O_PATH")
def test_a_failed_last_directory_close_closes_the_leaf(monkeypatch, tmp_path):
    def the_leaf_directory(path, flags, fd, dir_fd):
        # By what the open is, not by its name: an ancestor can be called f.md too.
        return dir_fd if not flags & os.O_DIRECTORY else None

    key, ledger = _walk_failing_a_close(monkeypatch, tmp_path, the_leaf_directory)

    # The whole walk ran, and the leaf was its last open.
    walked = [key.anchor, *key.parent.parts[1:], key.name]
    assert [entry["path"] for entry in ledger.opened] == walked


# ---- a just-written file without an inode (#4263) -------------------------------------


@pytest.fixture
def walks():
    """``open_written`` binds the open by the descriptor walk."""
    if not writer_mod._WALKS:
        pytest.skip("this platform does not walk by descriptor")


@pytest.fixture
def non_walking(monkeypatch):
    """A platform that neither walks nor names a descriptor: the open by path is not bound."""
    monkeypatch.setattr(writer_mod, "_WALKS", False)
    monkeypatch.setattr(writer_mod, "_descriptor_path", lambda fd: None)


@pytest.fixture(params=["walk", "non-walking"])
def route(request, monkeypatch):
    """The two ways ``open_written`` opens a file with no identity."""
    if request.param == "walk":
        if not writer_mod._WALKS:
            pytest.skip("this platform does not walk by descriptor")
    else:
        monkeypatch.setattr(writer_mod, "_WALKS", False)
    return request.param


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("target_text", [_B, ""], ids=["other-text", "empty-target"])
@pytest.mark.parametrize("where", ["leaf", "parent"])
def test_open_written_refuses_a_link_only_inside_the_open(
    tmp_path, monkeypatch, walks, where, target_text
):
    a, _b, swap, target, component = _prepare_link_swap(
        tmp_path, where, target_text, initial_text=_A
    )
    written = writer_mod.WrittenSource(Path(os.path.realpath(a)), None)
    injected = _link_inside_open(monkeypatch, swap, target, opened=a, component=component)

    with pytest.raises(writer_mod.SourcePathChangedError):
        writer_mod.open_written(written)

    assert len(injected) == 1
    assert not swap.is_symlink()


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("target_text", [_B, ""], ids=["other-text", "empty-target"])
@pytest.mark.parametrize("where", ["leaf", "parent"])
async def test_written_source_reindex_refuses_a_link_only_inside_the_open(
    components, engine, memory_dir, monkeypatch, walks, where, target_text
):
    storage = components.storage
    a, b, swap, target, component = _prepare_link_swap(memory_dir, where, target_text)
    await _indexed(engine, a, _A)
    engine._config.exclude_patterns = [f"**/{b.parent.name}/{b.name}"]
    assert engine.is_excluded(b)
    key, b_key = norm_path(a), norm_path(b)
    before = _contents_under(storage, key)
    assert before
    written = writer_mod.WrittenSource(Path(os.path.realpath(a)), None)
    injected = _link_inside_open(monkeypatch, swap, target, opened=a, component=component)

    stats = await engine.index_file(a, force=True, lock_held=True, written_source=written)

    assert stats.relinked_files == 1
    assert stats.indexed_chunks == 0
    assert len(injected) == 1
    assert not swap.is_symlink()
    assert _contents_under(storage, key) == before
    assert _contents_under(storage, b_key) == []
    assert _reason_under(storage, key) == RELINKED_HOLD


def test_open_written_without_identity_reads_the_file_on_a_non_walking_platform(
    tmp_path, monkeypatch, non_walking
):
    """The open by path and its two resolutions, never the bound open, whatever it would do."""
    a = tmp_path / "a.md"
    a.write_bytes(b"written bytes")
    key = Path(os.path.realpath(a))

    def bound(_path):
        raise AssertionError("a non-walking platform must not take the bound open")

    monkeypatch.setattr(writer_mod, "_open_bound_written", bound)

    with writer_mod.open_written(writer_mod.WrittenSource(key, None)) as handle:
        assert handle.read() == b"written bytes"


def test_open_written_without_identity_maps_missing_to_source_removed(tmp_path, route):
    absent = Path(os.path.realpath(tmp_path)) / "absent.md"
    with pytest.raises(writer_mod.SourceRemovedError, match="before it was re-indexed"):
        writer_mod.open_written(writer_mod.WrittenSource(absent, None))


@pytest.mark.requires_symlinks
def test_open_written_without_identity_refuses_a_dangling_link(tmp_path, route):
    a = tmp_path / "a.md"
    a.symlink_to(tmp_path / "gone.md")
    key = Path(os.path.realpath(tmp_path)) / "a.md"
    with pytest.raises(writer_mod.SourceReplacedError):
        writer_mod.open_written(writer_mod.WrittenSource(key, None))


# ---- a non-walking platform: the two resolutions stand in ------------------------------
#
# Each swap below may be refused before any open or after it; what is pinned is the
# refusal and that the written file is left as it was, not when the refusal came.


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("where", ["leaf", "parent"])
def test_non_walking_open_written_refuses_a_link_taken_away_after_the_open(
    tmp_path, monkeypatch, non_walking, where
):
    """In place before the open and gone right after it: the first resolution sees it."""
    a, _b, swap, target, _component = _prepare_link_swap(tmp_path, where, _B, initial_text=_A)
    key = Path(os.path.realpath(a))
    link = _temporary_link(swap, target)
    link.__enter__()
    real_open = os.open
    taken_away: list[str] = []

    def opener(path, *args, **kwargs):
        descriptor = real_open(path, *args, **kwargs)
        if not taken_away and os.fsdecode(path) == str(key):
            taken_away.append(str(path))
            link.__exit__(None, None, None)
        return descriptor

    monkeypatch.setattr(os, "open", opener)
    try:
        with pytest.raises(writer_mod.SourceReplacedError):
            writer_mod.open_written(writer_mod.WrittenSource(key, None))
    finally:
        if not taken_away:
            link.__exit__(None, None, None)

    assert not swap.is_symlink()
    assert a.read_text(encoding="utf-8") == _A


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("where", ["leaf", "parent"])
def test_non_walking_open_written_refuses_a_link_left_in_place(tmp_path, non_walking, where):
    a, _b, swap, target, _component = _prepare_link_swap(tmp_path, where, _B, initial_text=_A)
    key = Path(os.path.realpath(a))

    with _temporary_link(swap, target):
        with pytest.raises(writer_mod.SourceReplacedError):
            writer_mod.open_written(writer_mod.WrittenSource(key, None))

    assert a.read_text(encoding="utf-8") == _A


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("where", ["leaf", "parent"])
def test_non_walking_open_written_refuses_a_link_put_in_place_at_the_open(
    tmp_path, monkeypatch, non_walking, where
):
    """After the first resolution and left there: the second resolution sees it."""
    a, _b, swap, target, _component = _prepare_link_swap(tmp_path, where, _B, initial_text=_A)
    key = Path(os.path.realpath(a))
    link = _temporary_link(swap, target)
    real_open = os.open
    put: list[str] = []

    def opener(path, *args, **kwargs):
        if not put and os.fsdecode(path) == str(key):
            put.append(str(path))
            link.__enter__()
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", opener)
    try:
        with pytest.raises(writer_mod.SourceReplacedError):
            writer_mod.open_written(writer_mod.WrittenSource(key, None))
    finally:
        if put:
            link.__exit__(None, None, None)

    assert not swap.is_symlink()
    assert a.read_text(encoding="utf-8") == _A


def test_require_resolves_to_distinguishes_case_only_windows_siblings(monkeypatch):
    """``PureWindowsPath`` equality ignores case, so ``parts`` must be compared (#4300)."""
    source = PureWindowsPath(r"C:\vault\a.md")
    sibling = PureWindowsPath(r"C:\vault\A.md")
    monkeypatch.setattr(writer_mod, "resolve_path", lambda _path: sibling)

    with pytest.raises(writer_mod.SourceReplacedError):
        writer_mod._require_resolves_to(source, source, writer_mod._REINDEX)


@pytest.mark.parametrize("when", ["before", "after"])
def test_non_walking_open_written_refuses_a_case_only_sibling_resolution(
    tmp_path, monkeypatch, non_walking, when
):
    """On a case-sensitive Windows dir, resolving ``a.md`` to ``A.md`` is a replacement (#4300)."""
    a = tmp_path / "a.md"
    a.write_text(_A, encoding="utf-8")
    key = Path(os.path.realpath(a))
    sibling = key.with_name("A.md")
    real_resolve = writer_mod.resolve_path
    calls = 0
    target_call = 1 if when == "before" else 2

    def resolve(path):
        nonlocal calls
        if Path(path) == key:
            calls += 1
            if calls == target_call:
                return sibling
        return real_resolve(path)

    monkeypatch.setattr(writer_mod, "resolve_path", resolve)

    with pytest.raises(writer_mod.SourceReplacedError):
        writer_mod.open_written(writer_mod.WrittenSource(key, None))

    assert calls == target_call
    assert a.read_text(encoding="utf-8") == _A


# ---- ENXIO is a replacement on either route --------------------------------------------


def _open_answering_enxio(monkeypatch, route: str) -> None:
    def refusing(path, *_args, **_kwargs):
        raise OSError(errno.ENXIO, os.strerror(errno.ENXIO), os.fsdecode(path))

    # The walk route opens through ``_open_walked_leaf``; the other through the
    # ``_open_read_only`` opener ``open_written`` hands to ``_open_same_file``.
    name = "_open_walked_leaf" if route == "walk" else "_open_read_only"
    monkeypatch.setattr(writer_mod, name, refusing)


def test_open_written_without_identity_maps_enxio_to_replaced(tmp_path, monkeypatch, route):
    a = tmp_path / "a.md"
    a.write_text(_A, encoding="utf-8")
    _open_answering_enxio(monkeypatch, route)

    with pytest.raises(writer_mod.SourceReplacedError) as raised:
        writer_mod.open_written(writer_mod.WrittenSource(Path(os.path.realpath(a)), None))

    assert type(raised.value) is writer_mod.SourceReplacedError
    assert raised.value.__cause__.errno == errno.ENXIO


async def test_written_source_reindex_holds_enxio_as_relinked(
    components, engine, memory_dir, monkeypatch, route
):
    """``relinked_files`` is what ``mem_add`` reads to mark its provenance incomplete."""
    storage = components.storage
    a = memory_dir / "a.md"
    await _indexed(engine, a, _A)
    key = norm_path(a)
    before = _contents_under(storage, key)
    _open_answering_enxio(monkeypatch, route)

    stats = await engine.index_file(
        a,
        force=True,
        lock_held=True,
        written_source=writer_mod.WrittenSource(Path(os.path.realpath(a)), None),
    )

    assert stats.relinked_files == 1
    assert stats.indexed_chunks == 0
    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) == RELINKED_HOLD


# ---- a parent replaced on the walk route: removed if a plain file, changed if a link ----


def _parent_replaced_by_a_file(base: Path) -> Path:
    a = base / "sub" / "a.md"
    a.parent.mkdir(exist_ok=True)
    a.write_text(_A, encoding="utf-8")
    a.parent.rename(base / "sub.aside")
    a.parent.write_text("not a directory", encoding="utf-8")
    return a


def test_open_written_says_removed_when_a_parent_is_now_a_plain_file(tmp_path, walks):
    """As the open by path on main answers it (``ENOTDIR``), not as a relink."""
    a = _parent_replaced_by_a_file(tmp_path)

    with pytest.raises(writer_mod.SourceRemovedError, match="before it was re-indexed"):
        writer_mod.open_written(writer_mod.WrittenSource(Path(os.path.realpath(a)), None))


@pytest.mark.requires_symlinks
def test_open_written_still_refuses_a_parent_now_a_link(tmp_path, walks):
    a = tmp_path / "sub" / "a.md"
    a.parent.mkdir()
    a.write_text(_A, encoding="utf-8")
    key = Path(os.path.realpath(a))
    other = tmp_path / "other"
    other.mkdir()
    (other / "a.md").write_text(_B, encoding="utf-8")
    a.parent.rename(tmp_path / "sub.aside")
    a.parent.symlink_to(other, target_is_directory=True)

    with pytest.raises(writer_mod.SourcePathChangedError):
        writer_mod.open_written(writer_mod.WrittenSource(key, None))


def test_open_written_refuses_a_plain_parent_it_cannot_confirm(tmp_path, monkeypatch, walks):
    """Only a confirmed answer is taken: a failed look stays a changed path."""
    a = _parent_replaced_by_a_file(tmp_path)
    key = Path(os.path.realpath(a))
    real_stat = os.stat
    injected = False

    def failing_stat(path, *args, **kwargs):
        nonlocal injected
        if kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
            injected = True
            raise PermissionError(errno.EACCES, "denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(writer_mod.os, "stat", failing_stat)

    with pytest.raises(writer_mod.SourcePathChangedError):
        writer_mod.open_written(writer_mod.WrittenSource(key, None))
    assert injected


@pytest.mark.parametrize("retained", [False, True], ids=["held", "retained"])
async def test_written_source_reindex_keeps_a_source_whose_parent_is_now_a_file(
    components, engine, memory_dir, walks, retained
):
    """Missing-source retention, not a ``source_relinked`` hold that hides the chunks."""
    storage = components.storage
    a = memory_dir / "sub" / "a.md"
    await _indexed(engine, a, _A)
    key = norm_path(a)
    written = writer_mod.WrittenSource(Path(os.path.realpath(a)), None)
    before = _contents_under(storage, key)
    if retained:
        components.config.indexing.retain_missing_dirs = [memory_dir]
    a.parent.rename(memory_dir / "sub.aside")
    a.parent.write_text("not a directory", encoding="utf-8")

    stats = await engine.index_file(a, force=True, lock_held=True, written_source=written)

    assert stats.relinked_files == 0
    assert (stats.indexed_chunks, stats.deleted_chunks) == (0, 0)
    assert _contents_under(storage, key) == before
    assert _reason_under(storage, key) == (None if retained else _SOURCE_MISSING)
    hits, _ = await components.search_pipeline.search("falcon")
    assert bool(hits) is retained


@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize("split", [False, True])
async def test_missing_legacy_spelling_without_inode_does_not_block_index(
    components, engine, memory_dir, monkeypatch, split
):
    path = memory_dir / "café.md"
    await _indexed(engine, path, _A)
    db = components.storage._get_db()
    key = norm_path(path)
    legacy = unicodedata.normalize("NFD", key)
    db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (legacy, key))
    db.commit()
    if split:
        staged = memory_dir / "staged.md"
        await _indexed(engine, staged, _B)
        db.execute("UPDATE chunks SET source_file=? WHERE source_file=?", (key, norm_path(staged)))
        db.commit()
    old = _contents_under(components.storage, legacy)
    assert old
    path.write_text(_A.replace("falcon", "kestrel"), encoding="utf-8")
    original = os.lstat

    def mounted_lstat(name, *args, **kwargs):
        if name == legacy:
            raise FileNotFoundError(legacy)
        info = original(name, *args, **kwargs)
        return _NoInode(info) if name == key else info

    monkeypatch.setattr(os, "lstat", mounted_lstat)
    _inodeless(monkeypatch, path)
    for force in (False, True):
        stats = await engine.index_file(path, force=force)
        assert not stats.errors, stats
        assert _contents_under(components.storage, legacy) == old
        assert any("kestrel" in text for text in _contents_under(components.storage, key))


@pytest.mark.usefixtures("folds_unicode_forms")
async def test_receipt_hit_rechecks_fold_collision(engine, memory_dir, monkeypatch):
    nfc = memory_dir / "café.md"
    nfd = memory_dir / unicodedata.normalize("NFD", nfc.name)
    await _indexed(engine, nfd, _A)
    if nfc.exists():
        pytest.skip("volume folds Unicode forms")
    unchanged = engine._source_unchanged

    async def create_folded_entry(*args, **kwargs):
        nfc.write_text(_A, encoding="utf-8")
        return await unchanged(*args, **kwargs)

    monkeypatch.setattr(engine, "_source_unchanged", create_folded_entry)
    with pytest.raises(SourceRelinkedError):
        await engine.index_file(nfd)
    assert nfc.exists()
