"""``memory-migrate`` never replaces a file and never writes through a link (#4037).

The storage is a double: what is under test is the filesystem side, so every
test asserts the bytes of each file involved. Locks and moves are real.
"""

from __future__ import annotations

import errno
import os
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import click
import pytest

from memtomem.cli.context_cmd import _memory_migrate_run
from memtomem.context import _atomic, migrate
from memtomem.context.migrate import MigratePartialError, move_file_no_replace


@pytest.fixture
def tiers(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    project = root / "proj"
    t = SimpleNamespace(
        user=root / "user",
        shared=project / ".memtomem" / "memories",
        local=project / ".memtomem" / "memories.local",
        vault=root / "vault",
    )
    for d in (t.user, t.shared, t.local, t.vault, project / ".git"):
        d.mkdir(parents=True)
    t.src = t.user / "n.md"
    t.src.write_text("SRC\n", encoding="utf-8")
    t.dst = t.shared / "n.md"

    comp = MagicMock()
    comp.config.indexing.memory_dirs = [t.user]
    comp.config.indexing.project_memory_dirs = [t.shared]
    comp.config.indexing.read_only_memory_dirs = []
    comp.storage.count_chunks_by_source = AsyncMock(return_value=1)
    comp.storage.count_chunk_links_for_source = AsyncMock(return_value=0)
    comp.storage.update_chunks_scope_for_source = AsyncMock(return_value=1)
    t.indexing = comp.config.indexing
    t.update = comp.storage.update_chunks_scope_for_source

    @asynccontextmanager
    async def _components():
        yield comp

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _components)
    monkeypatch.chdir(project)
    return t


async def _run(*sources: Path, frm="user", to="project_shared", apply=True, confirm=True):
    err: list[str] = []
    try:
        await _memory_migrate_run(
            list(sources), frm, to, apply, False, confirm, stdout_buf=[], stderr_buf=err
        )
    except click.ClickException as exc:
        return exc.message, "\n".join(err)
    return None, "\n".join(err)


def _during_the_wait(monkeypatch, change):
    """Run *change* once, when the first sidecar is asked for."""
    real = _atomic.async_file_lock
    pending = [change]

    @asynccontextmanager
    async def lock(lock_path, *, timeout):
        if pending:
            pending.pop()()
        async with real(lock_path, timeout=timeout):
            yield

    monkeypatch.setattr(_atomic, "async_file_lock", lock)


def _names(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


def _notes(directory: Path) -> list[str]:
    return [n for n in _names(directory) if not n.endswith(".lock")]


# -- before the locks --------------------------------------------------------


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("apply", [False, True])
async def test_a_dangling_link_at_the_destination_is_refused(tiers, apply):
    tiers.indexing.read_only_memory_dirs = [tiers.vault]
    tiers.dst.symlink_to(tiers.vault / "planted.md")

    message, _ = await _run(tiers.src, apply=apply)

    assert "Target already exists" in message
    assert tiers.src.read_text() == "SRC\n"
    assert tiers.dst.is_symlink()
    assert _names(tiers.vault) == []


@pytest.mark.parametrize("apply", [False, True])
async def test_a_source_under_a_read_only_root_is_refused(tiers, apply):
    protected = tiers.local / "p.md"
    protected.write_text("PROT\n", encoding="utf-8")
    tiers.indexing.read_only_memory_dirs = [tiers.local]

    message, _ = await _run(protected, frm="project_local", apply=apply)

    assert "read-only index root" in message
    assert protected.read_text() == "PROT\n"
    assert _names(tiers.local) == ["p.md"]
    assert _names(tiers.shared) == []


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("swapped", ["name", "directory"])
async def test_a_link_made_during_the_prompt_creates_nothing_behind_it(tiers, monkeypatch, swapped):
    def confirm(*_args, **_kwargs):
        if swapped == "name":
            tiers.dst.symlink_to(tiers.vault / "planted.md")
        else:
            tiers.shared.rmdir()
            tiers.shared.symlink_to(tiers.vault, target_is_directory=True)
        return True

    monkeypatch.setattr(click, "confirm", confirm)
    message, _ = await _run(tiers.src, confirm=False)

    assert message is not None
    assert tiers.src.read_text() == "SRC\n"
    assert _names(tiers.vault) == []


@pytest.mark.requires_symlinks
async def test_a_link_made_after_the_checks_does_not_redirect_a_lock(tiers, monkeypatch):
    """The locks are keyed on the checked path, so no lock file lands beside the link's target."""
    keyed: list[tuple[Path, bool]] = []
    real_detached = _atomic.async_detached_source_lock

    @asynccontextmanager
    async def detached(path, *, timeout, resolved=False):
        keyed.append((path, resolved))
        async with real_detached(path, timeout=timeout, resolved=resolved):
            yield

    monkeypatch.setattr(_atomic, "async_detached_source_lock", detached)
    # The first thing computed after the checks.
    real_lock_path = _atomic.memory_lock_path

    def lock_path(path, *, resolved=False):
        if not os.path.lexists(tiers.dst):
            tiers.dst.symlink_to(tiers.vault / "planted.md")
        return real_lock_path(path, resolved=resolved)

    monkeypatch.setattr(_atomic, "memory_lock_path", lock_path)

    message, _ = await _run(tiers.src)

    assert "Target already exists" in message
    assert _names(tiers.vault) == []
    assert sorted(keyed) == [(tiers.dst, True), (tiers.src, True)]


def test_the_lock_keys_are_the_ones_other_writers_take(tiers):
    for path in (tiers.src, tiers.dst):
        assert _atomic.memory_lock_path(path, resolved=True) == _atomic.memory_lock_path(path)
        assert _atomic.detached_source_lock_key(
            path, resolved=True
        ) == _atomic.detached_source_lock_key(path)


# -- during the wait for the locks -------------------------------------------


async def test_a_destination_created_during_the_wait_is_kept_and_stops_the_batch(
    tiers, monkeypatch
):
    second = tiers.user / "z.md"
    second.write_text("SECOND\n", encoding="utf-8")
    taken = tiers.shared / "z.md"
    _during_the_wait(monkeypatch, lambda: taken.write_text("OTHER\n", encoding="utf-8"))

    message, _ = await _run(tiers.src, second)

    assert "Target already exists" in message
    assert taken.read_text() == "OTHER\n"
    assert (tiers.src.read_text(), second.read_text()) == ("SRC\n", "SECOND\n")
    assert _notes(tiers.shared) == ["z.md"]
    tiers.update.assert_not_awaited()


async def test_a_source_deleted_during_the_wait_is_a_message(tiers, monkeypatch):
    _during_the_wait(monkeypatch, tiers.src.unlink)

    message, _ = await _run(tiers.src)

    assert "no longer the regular file" in message
    assert _notes(tiers.shared) == []


@pytest.mark.requires_symlinks
async def test_a_source_replaced_by_a_link_during_the_wait_is_not_moved(tiers, monkeypatch):
    other = tiers.vault / "s.md"
    other.write_text("VAULT\n", encoding="utf-8")

    def swap():
        tiers.src.unlink()
        tiers.src.symlink_to(other)

    _during_the_wait(monkeypatch, swap)
    message, _ = await _run(tiers.src)

    assert "no longer the regular file" in message
    assert tiers.src.is_symlink()
    assert other.read_text() == "VAULT\n"
    assert _notes(tiers.shared) == []


@pytest.mark.requires_symlinks
async def test_a_read_only_root_that_starts_covering_the_source_is_honoured(tiers, monkeypatch):
    root = tiers.vault.parent / "protected"
    root.symlink_to(tiers.vault, target_is_directory=True)
    tiers.indexing.read_only_memory_dirs = [root]

    def retarget():
        root.unlink()
        root.symlink_to(tiers.user, target_is_directory=True)

    _during_the_wait(monkeypatch, retarget)
    message, _ = await _run(tiers.src)

    assert "read-only index root" in message
    assert tiers.src.read_text() == "SRC\n"
    assert _notes(tiers.shared) == []


async def test_a_lock_that_cannot_be_taken_is_a_message(tiers):
    (tiers.shared / ".n.md.lock").mkdir()

    message, _ = await _run(tiers.src)

    assert "nothing was moved" in message
    assert tiers.src.read_text() == "SRC\n"


# -- while the batch moves ---------------------------------------------------


@pytest.mark.parametrize(
    "change",
    ["deleted", pytest.param("linked", marks=pytest.mark.requires_symlinks)],
)
async def test_a_later_source_is_checked_again_before_its_move(tiers, change):
    second = tiers.user / "z.md"
    second.write_text("SECOND\n", encoding="utf-8")
    other = tiers.vault / "s.md"
    other.write_text("VAULT\n", encoding="utf-8")

    async def update(*_args):
        second.unlink()
        if change == "linked":
            second.symlink_to(other)
        return 1

    tiers.update.side_effect = update
    message, err = await _run(tiers.src, second)

    assert "no longer the regular file" in message
    assert "stopped at z.md: 1 of 2 migrated" in err
    assert "remaining 0 file(s) untouched" in err
    assert tiers.dst.read_text() == "SRC\n"
    assert _notes(tiers.shared) == ["n.md"]
    assert other.read_text() == "VAULT\n"


async def test_a_destination_created_after_the_last_check_is_kept(tiers, monkeypatch):
    real = migrate.move_file_no_replace

    def move(src, dst):
        dst.write_text("OTHER\n", encoding="utf-8")
        real(src, dst)

    monkeypatch.setattr(migrate, "move_file_no_replace", move)
    message, _ = await _run(tiers.src)

    assert "Target already exists" in message
    assert tiers.dst.read_text() == "OTHER\n"
    assert tiers.src.read_text() == "SRC\n"
    tiers.update.assert_not_awaited()


async def test_putting_a_note_back_does_not_replace_a_new_source(tiers):
    async def update(*_args):
        tiers.src.write_text("NEW SRC\n", encoding="utf-8")
        raise RuntimeError("db")

    tiers.update.side_effect = update
    message, err = await _run(tiers.src)

    assert "filesystem rollback failed" in message
    assert "Inspect both paths" in err
    assert tiers.src.read_text() == "NEW SRC\n"
    assert tiers.dst.read_text() == "SRC\n"


async def test_a_volume_without_an_exclusive_rename_is_named(tiers, monkeypatch):
    def unsupported(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(migrate, "rename_no_replace", unsupported)
    message, _ = await _run(tiers.src)

    assert "ExFAT" in message
    assert tiers.src.read_text() == "SRC\n"
    assert _notes(tiers.shared) == []
    tiers.update.assert_not_awaited()


async def test_a_partial_move_is_a_message(tiers, monkeypatch):
    def partial(src, dst):
        raise MigratePartialError("bytes are at X", src_path=src, dst_path=dst)

    monkeypatch.setattr(migrate, "move_file_no_replace", partial)
    message, _ = await _run(tiers.src)

    assert message == "bytes are at X"
    tiers.update.assert_not_awaited()


# -- move_file_no_replace ----------------------------------------------------


@pytest.fixture
def pair(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    src = a / "n.md"
    src.write_bytes(b"one\r\ntwo\n")
    os.utime(src, (1_000_000_000, 1_000_000_000))
    return src, b / "n.md"


@pytest.fixture(params=["one filesystem", "two filesystems"])
def filesystem(request, monkeypatch):
    if request.param == "two filesystems":
        _split_filesystems(monkeypatch)
    return request.param


def _split_filesystems(monkeypatch, before=lambda src, dst: None):
    """Make every rename between two directories answer ``EXDEV``."""
    real = migrate.rename_no_replace

    def rename(src, dst, *, allow_cross_parent=False):
        before(src, dst)
        if src.parent != dst.parent:
            raise OSError(errno.EXDEV, "Cross-device link", str(dst))
        real(src, dst, allow_cross_parent=allow_cross_parent)

    monkeypatch.setattr(migrate, "rename_no_replace", rename)


def test_a_move_carries_bytes_mode_and_time(pair, filesystem):
    src, dst = pair
    src.chmod(0o600)
    mode = src.stat().st_mode

    move_file_no_replace(src, dst)

    assert dst.read_bytes() == b"one\r\ntwo\n"
    assert dst.stat().st_mode == mode
    assert int(dst.stat().st_mtime) == 1_000_000_000
    assert _names(src.parent) == []
    assert _names(dst.parent) == ["n.md"]


@pytest.mark.parametrize(
    "occupant", ["file", pytest.param("link", marks=pytest.mark.requires_symlinks)]
)
def test_an_occupied_destination_is_left_alone(pair, filesystem, occupant):
    src, dst = pair
    missing = dst.parent / "missing"
    if occupant == "file":
        dst.write_bytes(b"other")
    else:
        dst.symlink_to(missing)

    with pytest.raises(FileExistsError):
        move_file_no_replace(src, dst)

    assert src.read_bytes() == b"one\r\ntwo\n"
    assert dst.read_bytes() == b"other" if occupant == "file" else dst.is_symlink()
    assert not missing.exists()
    assert _names(src.parent) == ["n.md"]
    assert _names(dst.parent) == ["n.md"]


def test_a_source_saved_again_during_a_copy_is_kept(pair, monkeypatch):
    src, dst = pair

    def save_again(_src, target):
        if target == dst and not src.exists():
            src.write_bytes(b"newer")

    _split_filesystems(monkeypatch, save_again)
    move_file_no_replace(src, dst)

    assert src.read_bytes() == b"newer"
    assert dst.read_bytes() == b"one\r\ntwo\n"
    assert _names(src.parent) == ["n.md"]


def test_a_source_that_cannot_be_put_back_is_reported_and_kept(pair, monkeypatch):
    src, dst = pair

    def both_names_taken(_src, target):
        if target == dst and not src.exists():
            src.write_bytes(b"newer")
            dst.write_bytes(b"other")

    _split_filesystems(monkeypatch, both_names_taken)
    with pytest.raises(MigratePartialError) as caught:
        move_file_no_replace(src, dst)

    assert (src.read_bytes(), dst.read_bytes()) == (b"newer", b"other")
    parked = [p for p in src.parent.iterdir() if p != src]
    assert [p.read_bytes() for p in parked] == [b"one\r\ntwo\n"]
    assert str(parked[0]) in caught.value.message


def test_a_refused_rename_leaves_the_source(pair, monkeypatch):
    src, dst = pair

    def unsupported(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(migrate, "rename_no_replace", unsupported)
    with pytest.raises(OSError) as caught:
        move_file_no_replace(src, dst)

    assert caught.value.errno == errno.ENOTSUP
    assert src.read_bytes() == b"one\r\ntwo\n"
    assert not dst.exists()
