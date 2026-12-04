"""Tests for ``memtomem.context.migrate`` and the ``mm context migrate`` CLI.

Covers PR-D C4: flat → dir layout normalization. The truth table in the
plan file has eight rows (`flat? × dir? × lock? × dirty?`); each is
exercised here as a unit test. CLI integration tests use ``CliRunner``
and stand on the same fixtures as the unit tests.

No wiki involvement — migrate is a pure filesystem + lockfile operation
(ADR-0008 Invariants 1 / 3), so unlike ``test_context_status`` we don't
need a ``wiki_root`` fixture.
"""

from __future__ import annotations

import errno
import shutil
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from memtomem.cli.context_cmd import context as context_group
from memtomem.context._names import InvalidNameError
from memtomem.context.lockfile import Lockfile, utcnow_iso8601_z
from memtomem.context.migrate import (
    MigrateRow,
    _is_flat_file_dirty,
    adopt_flat_to_dir,
    classify_migrate,
    migrate_one,
)


# ── helpers ──────────────────────────────────────────────────────────────


_ASSET_DIR_FILES = {"agents": "agent.md", "commands": "command.md"}


def _real_stage_rename():
    """The unpatched staging rename, captured before a test swaps it out.

    ``_stage_move`` stages with ``rename_no_replace`` rather than a bare
    ``os.rename`` (#2309), so an EXDEV simulation has to patch that name in
    migrate's namespace. Reading it off the module keeps a fake's passthrough
    honest: capturing ``os.rename`` instead would silently drop the
    exclusivity the staging claim depends on.
    """
    from memtomem.context import migrate as migrate_mod

    return migrate_mod.rename_no_replace


def test_stage_move_produces_an_internal_artifact_name(tmp_path: Path) -> None:
    """Move staging must be hidden from discovery (#2304).

    The move path matters more than the copy path: ``os.rename`` consumes the
    source, so between this call and the promote the staging tree is the only
    copy of the artifact. Hiding it is what keeps a crash from publishing it as
    a second canonical under the same frontmatter name.
    """
    from memtomem.context._names import internal_artifact_owner, is_internal_artifact_dir
    from memtomem.context.migrate import _stage_move

    src = tmp_path / "reviewer"
    src.mkdir()
    (src / "agent.md").write_text("---\nname: reviewer\n---\nbody\n", encoding="utf-8")

    claimed, holding = _stage_move(
        src, tmp_path / "dest" / src.name, name_hint="reviewer", label="agents/reviewer"
    )
    staging = claimed.path

    assert staging.is_dir()
    assert is_internal_artifact_dir(staging.name), staging.name
    assert internal_artifact_owner(staging.name) == "reviewer"
    # Pins the premise of the never-reap rule: on a same-fs move the source is
    # gone, so this staging tree is the only copy in existence. Nothing was
    # parked on the source side — the staging entry IS the source (#2313).
    assert holding is None
    assert not src.exists()


# ── #2309: a colliding staging name is never cleared ─────────────────


_FORCED_PID = "424242"
#: Staging suffixes handed out in order by :func:`_force_staging_suffix`.
#:
#: Four, not two, since #2313: an EXDEV move allocates a name for the staging
#: attempt that fails with EXDEV, then one for the holding entry, before the
#: copy-mode claim ever asks — so a cell that wants the COPY claim to collide
#: has to schedule what the two earlier calls consume.
_FORCED_HEX = ("aaaaaaaa", "bbbbbbbb", "cccccccc", "dddddddd")


def _force_staging_suffix(monkeypatch, *hexes: str) -> None:
    """Pin the staging suffix so a collision can be built on purpose.

    Reaching one for real needs pid reuse AND a 32-bit hex collision. The
    guard is what is under test, not the odds, so the suffix is forced. Both
    stagers spell the name in migrate's namespace, so patching it here covers
    move and copy alike.
    """
    from memtomem.context import migrate as migrate_mod

    remaining = list(hexes)

    def fake_token_hex(_n: int) -> str:
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    monkeypatch.setattr(migrate_mod.os, "getpid", lambda: int(_FORCED_PID))
    monkeypatch.setattr(migrate_mod.secrets, "token_hex", fake_token_hex)


def _crosses_stores(src, dst) -> bool:
    """Whether a rename leaves the directory its source sits in.

    The one shape a real ``EXDEV`` can take in this engine: staging into the
    DESTINATION store is the only rename the stager makes across parents.
    Parking the source in a holding entry beside itself and renaming that
    entry back are same-parent, same-filesystem by construction (#2313), so a
    fake that answered EXDEV to every call would make the copy fallback
    unreachable and quietly turn these cells into assertions about an error
    path instead of the one they name.
    """
    return Path(src).parent != Path(dst).parent


def _exdev_always(monkeypatch) -> None:
    """Force every CROSS-STORE staging rename to report EXDEV.

    Same-parent renames — the holding claim and its restore — delegate to the
    real primitive, so a cell using this fixture exercises the whole EXDEV
    path rather than stopping at the first rename (#2313).
    """
    import errno as _errno

    real_rename = _real_stage_rename()

    def always_exdev(src, dst, **kwargs):
        if _crosses_stores(src, dst):
            raise OSError(_errno.EXDEV, "Cross-device link", str(src))
        return real_rename(src, dst, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", always_exdev)


def _forced_staging_path(dst_parent: Path, name: str, hexpart: str) -> Path:
    return dst_parent / f".migrate-{name}-{_FORCED_PID}-{hexpart}.tmp"


def _plant(path: Path, kind: str, body: str = "leftover") -> Path:
    """Create a collider of *kind* at *path* and return it."""
    if kind == "file":
        path.write_text(body, encoding="utf-8")
    elif kind == "empty_dir":
        path.mkdir()
    elif kind == "full_dir":
        path.mkdir()
        (path / "agent.md").write_text(body, encoding="utf-8")
    elif kind == "dangling_link":
        path.symlink_to(path.parent / "nowhere-at-all")
    else:  # pragma: no cover - test bug
        raise AssertionError(f"unknown collider kind: {kind}")
    return path


def _collider_state(path: Path) -> tuple[str, str]:
    """What the collider is right now, as ``(shape, payload)``.

    Compared before and after, so a cell fails whether the entry was deleted,
    replaced by a different shape, or rewritten in place.
    """
    if path.is_symlink():
        return "link", os.readlink(path)
    if path.is_dir():
        names = sorted(p.name for p in path.iterdir())
        bodies = [(path / n).read_text(encoding="utf-8") for n in names if (path / n).is_file()]
        return "dir", repr((names, bodies))
    return "file", path.read_text(encoding="utf-8")


def _same_link_target(a: Path, b: Path) -> bool:
    """Whether two symlinks point at the same place, spelling aside.

    ``os.readlink`` on Windows reports an absolute link's substitution path in
    the extended-length ``\\\\?\\`` form, and that form is what production hands
    back to ``os.symlink`` — normalizing it there would damage UNC and
    long-path semantics, so the comparison is what has to be semantic. Both
    sides are dangling in one of the cells below, which rules out ``resolve``:
    ``os.path.realpath`` answers for a missing target too.
    """
    return os.path.realpath(os.readlink(a)) == os.path.realpath(os.readlink(b))


def _src_tree(tmp_path: Path, body: str = "source") -> Path:
    src = tmp_path / "src" / "reviewer"
    src.mkdir(parents=True)
    (src / "agent.md").write_text(body, encoding="utf-8")
    return src


def _src_file(tmp_path: Path, body: str = "source") -> Path:
    src = tmp_path / "src" / "reviewer.md"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text(body, encoding="utf-8")
    return src


class TestStagingCollisionNeverClearsTheCollider:
    """#2309: a staging-name collision fails closed; it never deletes.

    ``_stage_move`` reaches staging by renaming the source on the same
    filesystem, so between that rename and the promote the staging tree is the
    ONLY copy of the artifact. The predecessor cleared a colliding entry on the
    theory that pid plus 32 random bits made it our own crashed leftover — true,
    and still not a licence to delete it. Every cell below plants a collider,
    forces the collision, and pins that the collider's bytes AND the source
    both survive.

    The cells also pin what a plain ``os.rename`` cannot do: it replaces a file
    and an empty directory silently, and it cannot even see a dangling symlink
    (``Path.exists`` is False for one), so the old ``exists()`` guard skipped
    straight to a replace that unlinked it.
    """

    @pytest.mark.parametrize("collider", ["file", "empty_dir", "full_dir"])
    def test_move_refuses_and_keeps_both_sides(self, tmp_path, monkeypatch, collider):
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), collider)
        before = _collider_state(planted)
        src = _src_tree(tmp_path)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert _collider_state(planted) == before
        # The source is the other half: a stager that consumed src and THEN
        # failed would leave the artifact nowhere at all.
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"
        assert sorted(p.name for p in dst_parent.iterdir()) == [planted.name]

    @pytest.mark.requires_symlinks
    def test_move_refuses_a_dangling_symlink_collider(self, tmp_path, monkeypatch):
        """``Path.exists()`` is False for a dangling link — the old guard never
        fired on one and the replace below it unlinked it."""
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        planted = _plant(
            _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "dangling_link"
        )
        assert not planted.exists() and planted.is_symlink()
        before = _collider_state(planted)
        src = _src_tree(tmp_path)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert planted.is_symlink()
        assert _collider_state(planted) == before
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"

    @pytest.mark.parametrize(
        ("collider", "make_src"),
        [("file", _src_tree), ("full_dir", _src_file)],
        ids=["dir-src-file-collider", "file-src-dir-collider"],
    )
    def test_move_refuses_across_shape_mismatches(self, tmp_path, monkeypatch, collider, make_src):
        """A type mismatch is a different kernel refusal (``ENOTDIR`` /
        ``EISDIR`` / ``ENOTEMPTY``), and it must still preserve both sides."""
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), collider)
        before = _collider_state(planted)
        src = make_src(tmp_path)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert _collider_state(planted) == before
        assert src.exists()

    def test_a_broken_source_path_is_not_reported_as_a_busy_name(self, tmp_path, monkeypatch):
        """A failure that is not about our name must not become a busy name.

        Classifying by errno burned the retry and then announced a busy name for
        two paths that were never created — the confident-but-wrong diagnosis
        this whole change exists to avoid (Codex review). The errno itself is
        not portable and is deliberately NOT asserted: a regular file used as a
        directory component reports ``ENOTDIR`` on POSIX and ``ENOENT`` on
        Windows, and pinning either would pass on one platform while pinning
        nothing about the behaviour. What matters is the classification, so
        that is what this asserts.

        Pin: the original error escapes untyped, and neither staging name was
        left on disk to be mistaken for a leftover later.
        """
        from memtomem.context.migrate import TransferStagingBusyError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, *_FORCED_HEX)
        # A regular file used as a directory component: nothing about this
        # failure involves a staging name.
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("regular file", encoding="utf-8")
        src = blocker / "reviewer"

        with pytest.raises(OSError) as exc:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert not isinstance(exc.value, TransferStagingBusyError)
        assert list(dst_parent.iterdir()) == []
        assert blocker.read_text(encoding="utf-8") == "regular file"

    def test_move_retries_once_onto_a_fresh_suffix(self, tmp_path, monkeypatch):
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, *_FORCED_HEX)
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "full_dir")
        before = _collider_state(planted)
        src = _src_tree(tmp_path)

        claimed, holding = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )
        staging = claimed.path

        assert staging == _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[1])
        assert (staging / "agent.md").read_text(encoding="utf-8") == "source"
        assert holding is None
        assert not src.exists()
        assert _collider_state(planted) == before

    @pytest.mark.parametrize("src_kind", ["dir", "file"])
    def test_an_eexist_while_filling_is_not_a_name_collision(self, tmp_path, monkeypatch, src_kind):
        """The claim/fill split is the design; this is the cell that pins it.

        Only the exclusive-create runs inside the retry. An ``EEXIST`` raised
        LATER — while copying into an entry this process already owns — has a
        different cause, and retrying it against a fresh name would report a
        busy name for something that never collided. Pin: the original error
        escapes unchanged, no second staging name is even generated, and the
        cleanup removes exactly the one entry the claim created.
        """
        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import TransferStagingBusyError, _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, *_FORCED_HEX)

        names: list[Path] = []
        real_path = migrate_mod.transfer_staging_path

        def recording_path(parent, hint):
            generated = real_path(parent, hint)
            names.append(generated)
            return generated

        monkeypatch.setattr(migrate_mod, "transfer_staging_path", recording_path)

        sentinel = FileExistsError(errno.EEXIST, "File exists", "somewhere/inside")

        def exploding_fill(*args, **kwargs):
            raise sentinel

        if src_kind == "dir":
            monkeypatch.setattr(migrate_mod.shutil, "copytree", exploding_fill)
            src = _src_tree(tmp_path)
        else:
            monkeypatch.setattr(migrate_mod.shutil, "copy2", exploding_fill)
            src = _src_file(tmp_path)

        with pytest.raises(FileExistsError) as exc:
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert exc.value is sentinel
        assert not isinstance(exc.value, TransferStagingBusyError)
        # One name generated means the fill failure never reached the retry.
        assert len(names) == 1, names
        # Cleanup removed the entry the claim created, and nothing else.
        assert list(dst_parent.iterdir()) == []
        assert src.exists()

    def test_move_fails_closed_on_a_second_collision(self, tmp_path, monkeypatch):
        """Two distinct collided suffixes: one retry, then stop. Both leftovers
        stay — retrying forever would spin against a permanent obstruction, and
        clearing either is the bug this issue is about."""
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, *_FORCED_HEX)
        first = _plant(
            _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "full_dir", "first"
        )
        second = _plant(
            _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[1]), "full_dir", "second"
        )
        states = (_collider_state(first), _collider_state(second))
        src = _src_tree(tmp_path)

        with pytest.raises(TransferStagingBusyError) as exc:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert (_collider_state(first), _collider_state(second)) == states
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"

        # The message is the whole remediation: a leftover nothing reaps needs
        # the operator to look at it, so it has to say which paths and that
        # they were left alone. Constructed one-argument on purpose, so this is
        # the sentence the CLI prints rather than an ``[Errno …]`` form.
        message = str(exc.value)
        assert str(first) in message
        assert str(second) in message
        assert "was NOT removed" in message
        assert not message.startswith("[Errno")

    @pytest.mark.parametrize("collider", ["file", "empty_dir", "full_dir"])
    def test_exdev_fallback_refuses_and_keeps_both_sides(self, tmp_path, monkeypatch, collider):
        """The copy fallback claims exclusively too. Its cleanup runs only
        after a successful claim, so a refused claim leaves the collider
        untouched rather than tidying away someone else's bytes."""
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), collider)
        before = _collider_state(planted)
        src = _src_tree(tmp_path)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert _collider_state(planted) == before
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"

    def test_exdev_fallback_retries_onto_a_fresh_suffix(self, tmp_path, monkeypatch):
        """The COPY-mode claim retries, and the collider it steps over lives.

        The suffix schedule is what makes this cell witness anything. An EXDEV
        move spends one name on the staging attempt that reports EXDEV and a
        second on the holding entry, so a collider planted under the FIRST
        scheduled suffix would be met by that first attempt — the copy claim
        would then take a free name and the retry under test would never run
        while the cell stayed green (#2313 design gate).
        """
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        # Order: failed EXDEV staging claim, holding claim, then the copy
        # claim's first attempt (the collider) and its retry.
        _force_staging_suffix(
            monkeypatch,
            _FORCED_HEX[2],
            _FORCED_HEX[3],
            _FORCED_HEX[0],
            _FORCED_HEX[1],
        )
        _exdev_always(monkeypatch)
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "full_dir")
        before = _collider_state(planted)
        src = _src_tree(tmp_path)

        claimed, holding = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )
        staging = claimed.path

        assert staging == _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[1])
        assert (staging / "agent.md").read_text(encoding="utf-8") == "source"
        # The copy fallback reads the holding entry, so the source is gone
        # from its canonical path and its bytes are parked beside it.
        assert holding.path == _forced_staging_path(src.parent, "reviewer", _FORCED_HEX[3])
        assert not src.exists()
        assert (holding.path / "agent.md").read_text(encoding="utf-8") == "source"
        assert _collider_state(planted) == before

    @pytest.mark.requires_symlinks
    @pytest.mark.parametrize("target", ["dir", "file", "dangling"])
    def test_exdev_fallback_lands_a_symlink_source_as_a_link(self, tmp_path, monkeypatch, target):
        """The copy fallback must mirror the rename's symlink semantics.

        ``Path.is_dir`` follows links, so a top-level link to a DIRECTORY is
        the cell that catches a dispatch testing shape before linkness: that
        order takes the tree branch and materializes out-of-tree bytes into a
        possibly git-tracked destination tier. A dangling link is the cell that
        catches a copy which reads through the link.

        The two links are compared for the same TARGET, not the same string.
        Windows deliberately reports an absolute link's substitution path in the
        extended-length ``\\\\?\\`` form, and that form is what must be handed
        back to ``os.symlink`` — normalizing it in production would damage UNC
        and long-path semantics. A literal comparison would fail there while
        testing nothing about the behaviour.
        """
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)

        outside = tmp_path / "outside"
        if target == "dir":
            outside.mkdir()
            (outside / "secret.md").write_text("out-of-tree", encoding="utf-8")
        elif target == "file":
            outside.write_text("out-of-tree", encoding="utf-8")
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        src.symlink_to(outside)

        claimed, holding = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )
        staging = claimed.path

        assert staging.is_symlink()
        # The source link itself was parked, so the comparison is against the
        # holding entry — a link renamed to a sibling name keeps its target,
        # relative ones included, because the directory it resolves from has
        # not changed (#2313).
        assert holding is not None and holding.path.is_symlink()
        assert _same_link_target(staging, holding.path)
        assert not os.path.lexists(src)

        # A link and a copy both answer is_symlink()-adjacent questions the
        # same way through the link, so distinguish them by taking the target
        # away: a link goes dangling, a materialized copy would survive.
        if target == "dir":
            shutil.rmtree(outside)
            assert staging.is_symlink()
            assert not (dst_parent / staging.name / "secret.md").exists()

    @pytest.mark.requires_symlinks
    def test_a_file_claim_that_followed_a_link_is_not_a_claim(self, tmp_path, monkeypatch):
        """The exclusivity of the file claim, pinned as a property of the result.

        POSIX specifies ``O_CREAT | O_EXCL`` to fail with ``EEXIST`` when the
        final component is a symlink. Windows does not: its ``open`` follows a
        reparse point, so a dangling link on our staging name lets the create
        succeed against the link's missing target while the directory entry
        still belongs to whoever made the link. Believing we owned it would
        write the artifact through someone else's link, promote their link into
        the canonical destination, and let a later cleanup unlink an entry we
        never created.

        This cell states the guarantee without naming a platform: after a
        claim, whatever we hold is a regular file we created — never a link we
        followed. The real create runs against a planted dangling link, which
        POSIX refuses in the kernel.
        """
        from memtomem.context.migrate import _create_exclusive_file

        staging = tmp_path / "claimed"
        victim = tmp_path / "victims-target"
        staging.symlink_to(victim)
        assert staging.is_symlink() and not victim.exists()

        with pytest.raises(FileExistsError):
            _create_exclusive_file(staging)

        # The collider is intact and still a link, and nothing was left at the
        # target the create may have reached through it.
        assert staging.is_symlink()
        assert not victim.exists()

    @pytest.mark.requires_symlinks
    def test_a_windows_shaped_create_that_follows_a_link_is_undone(self, tmp_path, monkeypatch):
        """The same guarantee, with the Windows behaviour actually exercised.

        The cell above passes on POSIX because the kernel refuses first, so it
        witnesses nothing about the verification that carries the guarantee on
        Windows — delete that verification and the cell stays green here. This
        one supplies the missing witness by making ``os.open`` behave the way
        Windows does: follow the link, create the missing target, and hand back
        a descriptor as though the claim succeeded.

        Pin: the helper notices it holds a link rather than a file it created,
        removes the file it made at the link's target, and reports the name as
        taken so the caller moves to a fresh suffix.
        """
        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import _create_exclusive_file

        staging = tmp_path / "claimed"
        victim = tmp_path / "victims-target"
        staging.symlink_to(victim)

        real_open = os.open

        def following_open(path, flags, mode=0o777, **kwargs):
            # What Windows does: the reparse point is followed, so the create
            # lands on the link's target and the entry stays the link.
            if Path(path) == staging:
                return real_open(victim, flags & ~os.O_EXCL | os.O_CREAT, mode)
            return real_open(path, flags, mode, **kwargs)

        monkeypatch.setattr(migrate_mod.os, "open", following_open)

        with pytest.raises(FileExistsError):
            _create_exclusive_file(staging)

        assert staging.is_symlink()
        # The file the create made through the link is gone: O_EXCL proved we
        # made it, so undoing it restores what the other writer had.
        assert not victim.exists()

    @pytest.mark.requires_symlinks
    @pytest.mark.parametrize("target", ["dir", "dangling"])
    def test_the_recreated_link_keeps_the_sources_link_kind(self, tmp_path, monkeypatch, target):
        """Windows has two kinds of symlink and cannot infer which to make.

        ``os.symlink`` there takes ``target_is_directory`` and infers it from
        the target — which is exactly what a DANGLING link does not have, so a
        directory link would come back as a file link. POSIX has one kind and
        ignores the flag, so this cell runs everywhere and only bites on
        Windows.

        Pinned through the observable property rather than the flag: the
        recreated entry reports the same link kind as the source did.
        """
        from memtomem.context.migrate import _link_target_is_directory, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)

        outside = tmp_path / "outside"
        if target == "dir":
            outside.mkdir()
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        src.symlink_to(outside, target_is_directory=(target == "dir"))

        # Read the kind while the source is still there: staging parks it
        # under the holding name, and on Windows a missing path answers False
        # to this question while a directory-link staging entry answers True,
        # so asking afterwards would compare a real answer with an absence.
        expected_kind = _link_target_is_directory(src)

        claimed, holding = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )
        staging = claimed.path

        assert staging.is_symlink()
        assert _link_target_is_directory(staging) == expected_kind
        assert holding is not None
        assert _link_target_is_directory(holding.path) == expected_kind

    @pytest.mark.requires_symlinks
    @pytest.mark.parametrize("target", ["dir", "dangling"])
    def test_the_link_kind_flag_is_passed_to_symlink(self, tmp_path, monkeypatch, target):
        """The everywhere-witness for the link-kind flag.

        The cell above compares the two links' kinds, which on POSIX is
        ``False == False`` however the flag is passed — drop the argument
        entirely and it stays green here, so it witnesses nothing off Windows.
        This one watches the call instead: whatever ``os.symlink`` is asked to
        make must carry the source link's own kind, which is the fact Windows
        needs and cannot infer for a dangling target.
        """
        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import _link_target_is_directory, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)

        outside = tmp_path / "outside"
        if target == "dir":
            outside.mkdir()
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        src.symlink_to(outside, target_is_directory=(target == "dir"))

        seen: list[object] = []
        real_symlink = os.symlink

        def recording_symlink(target_, path, *args, **kwargs):
            seen.append(kwargs.get("target_is_directory", "<not passed>"))
            return real_symlink(target_, path, *args, **kwargs)

        monkeypatch.setattr(migrate_mod.os, "symlink", recording_symlink)
        # Read before staging: the source is parked under the holding name by
        # the time the call returns, and on Windows a missing path answers
        # False to this question whatever the link was.
        expected_kind = _link_target_is_directory(src)

        _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert seen == [expected_kind], seen

    def test_a_junction_shaped_source_is_refused_rather_than_followed(self, tmp_path, monkeypatch):
        """The everywhere-witness for the junction refusal.

        Junctions exist only on Windows, so the real-junction cell below skips
        everywhere else and the rule would ship unwitnessed on the platform
        this runs on. Here ``is_junction`` is made to answer True for the
        source, which is the only thing the dispatch consults, so the refusal
        is exercised on every platform.
        """
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)

        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("out-of-tree", encoding="utf-8")
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        src.mkdir()
        (src / "agent.md").write_text("source", encoding="utf-8")

        real_is_junction = Path.is_junction
        monkeypatch.setattr(Path, "is_junction", lambda self: self == src or real_is_junction(self))

        with pytest.raises(OSError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        # Nothing was staged, and the source is untouched.
        assert list(dst_parent.iterdir()) == []
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"

    @pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows-only")
    def test_a_directory_junction_source_is_refused_rather_than_followed(
        self, tmp_path, monkeypatch
    ):
        """A junction is not a symlink, and copytree recurses INTO one.

        So it slips past a linkness test and reaches the tree branch, where
        ``copytree(symlinks=True)`` walks through it and materializes
        out-of-tree bytes into the destination store — the no-deref contract
        broken by a shape the check did not name. It cannot be reproduced with
        ``os.symlink`` either, so the engine refuses instead of silently
        turning it into something else.
        """
        import subprocess

        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)

        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("out-of-tree", encoding="utf-8")
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(src), str(outside)],
            check=True,
            capture_output=True,
        )
        assert src.is_junction()

        with pytest.raises(OSError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        # Nothing was materialized, and the junction itself is untouched.
        assert list(dst_parent.iterdir()) == []
        assert src.is_junction()
        assert (outside / "secret.md").read_text(encoding="utf-8") == "out-of-tree"

    @pytest.mark.requires_symlinks
    def test_exdev_fallback_refuses_a_symlink_source_onto_a_collider(self, tmp_path, monkeypatch):
        from memtomem.context.migrate import _stage_move, TransferStagingBusyError

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        _exdev_always(monkeypatch)
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "full_dir")
        before = _collider_state(planted)

        outside = tmp_path / "outside"
        outside.mkdir()
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir(parents=True)
        src.symlink_to(outside)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert _collider_state(planted) == before
        assert src.is_symlink()


class TestPromoteMoveRefusesAnOccupiedDestination:
    """#2312 — the promote refuses through the syscall, not a check.

    ``_promote_move`` used to read ``dst.exists()`` and then call
    ``os.replace``. Both halves leaked: the check cannot see a dangling
    symlink, and ``os.replace`` silently replaces a regular file or an
    EMPTY directory. Only a non-empty directory happened to fail, which is
    what made the old destination-race coverage indistinguishable from a
    real guard.

    These call the helper directly, with the destination already occupied.
    The pre-occupied file / empty-dir cells passed before the fix too (the
    old check caught them); they are here so the refusal TYPE and message
    survive the primitive swap. The dangling-link cells are the ones the
    old shape got wrong, and the race window itself is pinned in
    ``test_context_transfer.py``.
    """

    @staticmethod
    def _staging(tmp_path: Path, shape: str):  # -> StagingClaim (imported in-body)
        """A ready-to-promote staging CLAIM beside the destination.

        ``_promote_move`` takes the claim, not the path (#2314): promotion
        consumes the entry, so it verifies the pathname still names the object
        the claim recorded before renaming it onto the canonical name.
        """
        from memtomem.context.migrate import StagingClaim

        staging = tmp_path / "dest" / ".migrate-foo-1-aaaaaaaa.tmp"
        staging.parent.mkdir(parents=True, exist_ok=True)
        if shape == "dir":
            staging.mkdir()
            (staging / "agent.md").write_text("staged", encoding="utf-8")
        else:
            staging.write_text("staged", encoding="utf-8")
        return StagingClaim.capture(staging)

    @pytest.mark.parametrize("staging_shape", ["dir", "flat"])
    @pytest.mark.parametrize(
        "collider",
        [
            "file",
            "empty_dir",
            "full_dir",
            pytest.param("dangling_link", marks=pytest.mark.requires_symlinks),
        ],
    )
    def test_refuses_and_keeps_both_sides(self, tmp_path, staging_shape, collider):
        from memtomem.context.migrate import _promote_move

        staging = self._staging(tmp_path, staging_shape)
        staged_before = _collider_state(staging.path)
        dst = _plant(tmp_path / "dest" / "foo", collider)
        before = _collider_state(dst)

        with pytest.raises(FileExistsError, match="destination already exists"):
            _promote_move(staging, dst)

        # Neither side moved: the occupant is untouched and staging still
        # holds the bytes, so the caller's rollback still has something to
        # roll back.
        assert _collider_state(dst) == before
        assert _collider_state(staging.path) == staged_before

    @pytest.mark.parametrize("staging_shape", ["dir", "flat"])
    def test_promotes_onto_a_free_name(self, tmp_path, staging_shape):
        from memtomem.context.migrate import _promote_move

        staging = self._staging(tmp_path, staging_shape)
        dst = tmp_path / "dest" / "foo"

        _promote_move(staging, dst)

        assert not staging.path.exists()
        assert _collider_state(dst) == ("dir", repr((["agent.md"], ["staged"]))) or dst.is_file()

    def test_a_missing_staging_is_not_reported_as_a_collision(self, tmp_path):
        """``ENOENT`` must stay ``ENOENT``.

        For a move, staging is the ONLY copy of the artifact — "it is not
        there" and "something else is in the way" are different
        emergencies, and only the second one is a collision.
        """
        from memtomem.context.migrate import StagingClaim, _promote_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()

        # An absent entry is not an identity mismatch — the claim check lets it
        # through so the rename's own ENOENT is what the caller sees (#2314).
        gone = StagingClaim.capture(dst_parent / ".migrate-gone.tmp")

        with pytest.raises(OSError) as exc_info:
            _promote_move(gone, dst_parent / "foo")

        assert not isinstance(exc_info.value, FileExistsError)
        assert exc_info.value.errno == errno.ENOENT

    @pytest.mark.parametrize("collider", ["file", "full_dir"])
    def test_an_unrelated_failure_propagates_even_when_dst_exists(
        self, tmp_path, monkeypatch, collider
    ):
        """Classification is by errno, never by "is something at dst".

        A rule of "collision, OR the destination exists" would report an
        ``EIO`` — or the ``ENOENT`` above — as an ordinary collision
        whenever the name happened to be taken, sending the caller down a
        remediation path for a problem it does not have.
        """
        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import _promote_move

        staging = self._staging(tmp_path, "dir")
        dst = _plant(tmp_path / "dest" / "foo", collider)

        def raise_eio(*_args, **_kwargs):
            raise OSError(errno.EIO, "I/O error", str(dst))

        monkeypatch.setattr(migrate_mod, "rename_no_replace", raise_eio)

        with pytest.raises(OSError) as exc_info:
            _promote_move(staging, dst)

        assert not isinstance(exc_info.value, FileExistsError)
        assert exc_info.value.errno == errno.EIO

    def test_enotdir_with_nothing_at_dst_is_not_a_collision(self, tmp_path):
        """``ENOTDIR`` is ambiguous, so it is settled by looking (#2312).

        The kernel reports it both for an occupied destination and for a
        broken path component. Ensuring ``dst.parent`` does not PIN it: a
        writer outside our lock can replace the store directory with a
        file in that window, and nothing at ``dst`` exists at all. Calling
        that "destination already exists" sends the operator hunting for a
        collision that is not there, while the real event — the parent,
        and the staged artifact inside it, are gone — goes unnamed.

        Real syscall, no monkeypatch, and the step that actually fails
        first is the ``mkdir``: ``exist_ok=True`` still raises when the
        path is a file, and that raise is a ``FileExistsError`` — this
        function's own signal for a taken destination. Hence the explicit
        translation.
        """
        from memtomem.context.migrate import StagingClaim, _promote_move

        store = tmp_path / "store"
        store.mkdir()
        staging_path = store / ".migrate-foo-1-aaaaaaaa.tmp"
        staging_path.mkdir()
        staging = StagingClaim.capture(staging_path)
        dst = store / "foo"
        # An outside writer replaces the whole store directory with a file.
        shutil.rmtree(store)
        store.write_text("not a directory any more\n", encoding="utf-8")

        with pytest.raises(OSError) as exc_info:
            _promote_move(staging, dst)

        assert exc_info.value.errno == errno.ENOTDIR
        assert not isinstance(exc_info.value, FileExistsError)
        assert not os.path.lexists(dst)

    def test_an_ambiguous_errno_without_an_occupant_propagates(self, tmp_path, monkeypatch):
        """``ENOTDIR`` from the rename itself, with ``dst`` free, is not ours.

        The reachable shape of this — the store directory replaced by a
        file — is caught one step earlier by the ``mkdir`` translation, so
        this forces the errno to witness the conjunction directly. Without
        it the ``lexists`` half is unpinned and a later edit could drop it
        back to a bare errno test.
        """
        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import _promote_move

        staging = self._staging(tmp_path, "dir")
        dst = tmp_path / "dest" / "foo"

        def raise_enotdir(*_args, **_kwargs):
            raise OSError(errno.ENOTDIR, "Not a directory", str(dst))

        monkeypatch.setattr(migrate_mod, "rename_no_replace", raise_enotdir)

        with pytest.raises(OSError) as exc_info:
            _promote_move(staging, dst)

        assert not isinstance(exc_info.value, FileExistsError)
        assert exc_info.value.errno == errno.ENOTDIR
        assert not os.path.lexists(dst)

    def test_an_ambiguous_errno_with_an_occupant_is_a_collision(self, tmp_path, monkeypatch):
        """The other half of the conjunction: ``ENOTDIR`` + something there.

        Kept as a pinned pair with the test above so a future edit cannot
        satisfy one by dropping ``ENOTDIR`` from the classification
        entirely. Forced, because the platforms measured answer ``EEXIST``
        for a shape mismatch — but a filesystem or platform that spells it
        ``ENOTDIR`` must still be reported as the collision it is.
        """
        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import _promote_move

        staging = self._staging(tmp_path, "dir")
        dst = _plant(tmp_path / "dest" / "foo", "file")

        def raise_enotdir(*_args, **_kwargs):
            raise OSError(errno.ENOTDIR, "Not a directory", str(dst))

        monkeypatch.setattr(migrate_mod, "rename_no_replace", raise_enotdir)

        with pytest.raises(FileExistsError, match="destination already exists"):
            _promote_move(staging, dst)

    def test_the_cross_parent_invariant_survives_an_occupied_destination(self, tmp_path):
        """A promote from another directory is a caller bug, not a collision.

        The primitive refuses a cross-parent promote with ``EXDEV`` on
        purpose (#2309 kept that default for exactly this call site). If an
        occupied destination could turn that into ``FileExistsError`` the
        early refusal would be silently downgraded to a routine collision.
        """
        from memtomem.context.migrate import StagingClaim, _promote_move

        staging_path = tmp_path / "elsewhere" / ".migrate-foo-1-aaaaaaaa.tmp"
        staging_path.parent.mkdir(parents=True)
        staging_path.mkdir()
        staging = StagingClaim.capture(staging_path)
        (tmp_path / "dest").mkdir(parents=True)
        dst = _plant(tmp_path / "dest" / "foo", "full_dir")

        with pytest.raises(OSError) as exc_info:
            _promote_move(staging, dst)

        assert not isinstance(exc_info.value, FileExistsError)
        assert exc_info.value.errno == errno.EXDEV


def _usurp(path: Path) -> Path:
    """Rename whatever is at *path* aside and put a FOREIGN entry in its place.

    The two halves are both load-bearing (#2314). The rename-aside is why a
    by-name cleanup is a bug and not merely a redundancy: the object we created
    survives under a name we no longer know, so deleting the pathname destroys
    something that is not ours AND fails to reclaim what is. The replacement is
    what a by-name cleanup actually removes.

    Returns the aside path so a cell can assert both sides survived.
    """
    aside = path.with_name(path.name + ".aside")
    path.rename(aside)
    if aside.is_dir() and not aside.is_symlink():
        path.mkdir()
        # ``mkdir`` masks its mode with the ambient umask, and this suite sets
        # a pathological one in places (0o177 clears the owner-exec bit), so an
        # explicit chmod is what keeps this replacement readable whatever ran
        # before it in the same worker.
        path.chmod(0o700)
        (path / "theirs.md").write_text("theirs", encoding="utf-8")
    else:
        path.write_text("theirs", encoding="utf-8")
    return aside


class TestStagingCleanupActsOnTheObjectItClaimed:
    """#2314: a claim proves ownership of a NAME, at one instant only.

    #2309 made the claim exclusive, which settles who owned the pathname when
    the claim ran. Every cleanup afterwards then reached for the pathname
    again — so an entry renamed aside and replaced between the claim and the
    cleanup meant the cleanup deleted a stranger's object while ours leaked on
    under another name. These cells drive that replacement at each removal
    site and assert BOTH sides survive.

    The actor is external and targeted (it must know a pathname carrying our
    pid and 32 bits of randomness generated moments earlier), so these are
    simulations of a narrow race, not of an in-tree writer — the issue sizes
    that honestly and the fix is correspondingly cheap.
    """

    def test_a_failed_tree_fill_does_not_delete_a_replacement(self, tmp_path, monkeypatch):
        import shutil as _shutil

        from memtomem.context.migrate import _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        staged = _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0])
        src = _src_tree(tmp_path)
        aside: list[Path] = []

        def usurp_then_fail(*_args, **_kwargs):
            aside.append(_usurp(staged))
            raise OSError(errno.EIO, "I/O error during copy")

        monkeypatch.setattr(_shutil, "copytree", usurp_then_fail)

        with pytest.raises(OSError) as exc_info:
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert exc_info.value.errno == errno.EIO
        assert (staged / "theirs.md").read_text(encoding="utf-8") == "theirs"
        assert aside[0].is_dir()

    def test_a_failed_file_fill_does_not_delete_a_replacement(self, tmp_path, monkeypatch):
        import shutil as _shutil

        from memtomem.context.migrate import _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        staged = _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0])
        src = tmp_path / "reviewer.md"
        src.write_text("source", encoding="utf-8")
        aside: list[Path] = []

        def usurp_then_fail(*_args, **_kwargs):
            aside.append(_usurp(staged))
            raise OSError(errno.EIO, "I/O error during copy")

        monkeypatch.setattr(_shutil, "copy2", usurp_then_fail)

        with pytest.raises(OSError) as exc_info:
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert exc_info.value.errno == errno.EIO
        assert staged.read_text(encoding="utf-8") == "theirs"
        assert aside[0].is_file()

    def test_a_cleanup_that_removes_nothing_says_so(self, tmp_path, monkeypatch, caplog):
        """The leftover is invisible to discovery, so declining is not silent."""
        import logging as _logging
        import shutil as _shutil

        from memtomem.context.migrate import _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        staged = _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0])
        src = _src_tree(tmp_path)

        def usurp_then_fail(*_args, **_kwargs):
            _usurp(staged)
            raise OSError(errno.EIO, "I/O error during copy")

        monkeypatch.setattr(_shutil, "copytree", usurp_then_fail)
        caplog.set_level(_logging.WARNING, logger="memtomem.context.migrate")

        with pytest.raises(OSError):
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert any(
            str(staged) in r.getMessage() and "identity changed out of band" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

    def test_an_unreadable_identity_refuses_to_remove(self, tmp_path, monkeypatch):
        """Cannot prove it is ours → do not touch it (the standing asymmetry).

        ``identity is None`` means the ``lstat`` right after our own successful
        claim failed, which is anomalous — and indistinguishable from the race
        being defended against. A leaked staging tree is cheap; a destroyed
        canonical is not (``_names.REAPABLE_INTERNAL_ARTIFACT_KINDS`` encodes
        the same trade), so the entry is preserved.
        """
        import shutil as _shutil

        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        staged = _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0])
        src = _src_tree(tmp_path)
        monkeypatch.setattr(migrate_mod, "_staging_identity", lambda _path: None)

        def fail(*_args, **_kwargs):
            raise OSError(errno.EIO, "I/O error during copy")

        monkeypatch.setattr(_shutil, "copytree", fail)

        with pytest.raises(OSError):
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert staged.is_dir(), "an entry we cannot prove is ours must be preserved"

    @staticmethod
    def _zero_inode(monkeypatch, target: Path) -> None:
        """Make *target* answer ``st_ino == 0``, as an identity-less FS does."""
        real_lstat = Path.lstat

        class _Zeroed:
            def __init__(self, info):
                self._info = info

            def __getattr__(self, name):
                return getattr(self._info, name)

            st_ino = 0

        def lstat(self, *args, **kwargs):
            info = real_lstat(self, *args, **kwargs)
            return _Zeroed(info) if self == target else info

        monkeypatch.setattr(Path, "lstat", lstat)

    def test_a_filesystem_without_file_identity_reports_none(self, tmp_path, monkeypatch, caplog):
        """Zero is not an identity — comparing zeros passes for anything.

        A check that cannot fail is worse than no check, because the next
        reader believes it. The probe returns ``None`` (not provably ours) and
        says why, since the consequence — refusing to promote — would otherwise
        look like corruption rather than a platform limit.
        """
        import logging as _logging

        from memtomem.context.migrate import _staging_identity

        entry = tmp_path / ".migrate-reviewer-424242-aaaaaaaa.tmp"
        entry.mkdir()
        assert _staging_identity(entry) is not None
        self._zero_inode(monkeypatch, entry)
        caplog.set_level(_logging.WARNING, logger="memtomem.context.migrate")

        assert _staging_identity(entry) is None
        assert any("does not report file identity" in r.getMessage() for r in caplog.records)

    def test_an_unprovable_entry_is_neither_promoted_nor_removed(self, tmp_path, monkeypatch):
        """Both verbs fail closed on an identity the platform cannot supply."""
        from memtomem.context.migrate import (
            StagingClaim,
            StagingIdentityLostError,
            _discard_claimed_staging,
        )

        entry = tmp_path / ".migrate-reviewer-424242-aaaaaaaa.tmp"
        entry.mkdir()
        (entry / "agent.md").write_text("staged", encoding="utf-8")
        self._zero_inode(monkeypatch, entry)
        claim = StagingClaim.capture(entry)

        assert claim.identity is None
        with pytest.raises(StagingIdentityLostError, match="does not report file identity"):
            claim.assert_still_ours("promote onto the canonical name")
        _discard_claimed_staging(claim)
        assert (entry / "agent.md").exists(), "an unprovable entry must be preserved"

    @pytest.mark.parametrize(
        "replacement",
        [
            "file",
            "empty_dir",
            "full_dir",
            pytest.param("dangling_link", marks=pytest.mark.requires_symlinks),
        ],
    )
    def test_no_replacement_shape_is_removed(self, tmp_path, monkeypatch, replacement):
        """The removal ladder branches on SHAPE, so every shape gets a cell.

        ``_remove_staging_entry`` takes a different arm for a link, a
        directory and a file, and a cleanup that reached the wrong arm would
        still delete a stranger's entry — a dangling link is invisible to
        ``exists()`` and a link to a directory answers ``is_dir()``. The
        identity gate has to come before all of them, whatever the replacement
        looks like and whatever our own entry was.
        """
        import shutil as _shutil

        from memtomem.context.migrate import _stage_copy_into

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        _force_staging_suffix(monkeypatch, _FORCED_HEX[0])
        staged = _forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0])
        src = _src_tree(tmp_path)

        planted: list[tuple[str, str]] = []

        def usurp_then_fail(*_args, **_kwargs):
            staged.rename(staged.with_name(staged.name + ".aside"))
            if replacement == "dangling_link":
                staged.symlink_to(tmp_path / "no-such-target")
            else:
                _plant(staged, replacement, body="theirs")
            planted.append(_collider_state(staged))
            raise OSError(errno.EIO, "I/O error during copy")

        monkeypatch.setattr(_shutil, "copytree", usurp_then_fail)

        with pytest.raises(OSError):
            _stage_copy_into(src, dst_parent, name_hint="reviewer")

        assert os.path.lexists(staged), f"the {replacement} replacement was removed"
        assert _collider_state(staged) == planted[0], "the replacement was altered"
        # The claim's own entry — an empty directory here, since the fill never
        # ran — is still on disk under the name the usurper gave it.
        assert staged.with_name(staged.name + ".aside").is_dir()

    def test_promote_refuses_to_publish_a_replacement(self, tmp_path):
        """Promotion is the consumer whose failure is not a leak.

        Renaming the pathname onto the canonical name would publish bytes Gate
        A scanned on a DIFFERENT object — the scan ran against the entry we
        created, the promote would move the one that replaced it.
        """
        from memtomem.context.migrate import (
            StagingClaim,
            StagingIdentityLostError,
            _promote_move,
        )

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        staged = dst_parent / ".migrate-foo-1-aaaaaaaa.tmp"
        staged.mkdir()
        (staged / "agent.md").write_text("scanned", encoding="utf-8")
        claim = StagingClaim.capture(staged)
        aside = _usurp(staged)
        dst = dst_parent / "foo"

        with pytest.raises(StagingIdentityLostError, match="was replaced out of band"):
            _promote_move(claim, dst)

        assert not os.path.lexists(dst), "a stranger's entry must not reach the canonical name"
        assert (staged / "theirs.md").read_text(encoding="utf-8") == "theirs"
        assert (aside / "agent.md").read_text(encoding="utf-8") == "scanned"


def _write_flat(project: Path, asset_type: str, name: str, body: bytes) -> Path:
    target = project / ".memtomem" / asset_type / f"{name}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    return target


def _write_dir(project: Path, asset_type: str, name: str, body: bytes) -> Path:
    target = project / ".memtomem" / asset_type / name / _ASSET_DIR_FILES[asset_type]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    return target


def _add_lock_entry(project: Path, asset_type: str, name: str) -> str:
    installed_at = utcnow_iso8601_z()
    Lockfile.at(project).upsert_entry(
        asset_type, name, wiki_commit="0" * 40, installed_at=installed_at
    )
    return installed_at


def _bump_mtime(path: Path, *, seconds_in_future: float = 60.0) -> None:
    future = datetime.now(timezone.utc).timestamp() + seconds_in_future
    os.utime(path, (future, future))


# ── _is_flat_file_dirty ──────────────────────────────────────────────────


def test_is_flat_file_dirty_strict_gt(tmp_path: Path) -> None:
    """Equality with installed_at is clean; only strictly newer is dirty."""
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")

    # Identical mtime → clean (mirrors dirty.py contract).
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))
    entry = Lockfile.at(tmp_path).read_entry("agents", "foo")
    assert entry is not None
    assert _is_flat_file_dirty(flat, entry) is False

    # Strictly later → dirty.
    _bump_mtime(flat)
    assert _is_flat_file_dirty(flat, entry) is True


def test_is_flat_file_dirty_missing_installed_at_returns_false(tmp_path: Path) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    assert _is_flat_file_dirty(flat, {}) is False
    assert _is_flat_file_dirty(flat, {"installed_at": 123}) is False


# ── classify_migrate (8-row truth table) ─────────────────────────────────


def test_classify_flat_only_with_lock_clean(tmp_path: Path) -> None:
    """Row 1: flat ✓, dir ✗, lock ✓, clean → state=migrate."""
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "migrate"
    assert rows[0].flat_dirty is False
    assert rows[0].asset_type == "agents"
    assert rows[0].name == "foo"


def test_classify_flat_only_with_lock_dirty(tmp_path: Path) -> None:
    """Row 2: flat ✓, dir ✗, lock ✓, dirty → state=refuse_dirty."""
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "refuse_dirty"
    assert rows[0].flat_dirty is True


def test_classify_flat_only_no_lock(tmp_path: Path) -> None:
    """Row 3: flat ✓, dir ✗, lock ✗ → state=skip_manual."""
    _write_flat(tmp_path, "agents", "foo", b"v1\n")

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "skip_manual"
    assert rows[0].flat_dirty is None
    assert rows[0].has_lock_entry is False


def test_classify_dir_only(tmp_path: Path) -> None:
    """Row 4: flat ✗, dir ✓ → state=noop (already migrated)."""
    _write_dir(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "noop"


def test_classify_flat_plus_dir_clean(tmp_path: Path) -> None:
    """Row 5: flat ✓, dir ✓, lock ✓, clean → state=cleanup_flat."""
    flat = _write_flat(tmp_path, "agents", "foo", b"flat-bytes\n")
    _write_dir(tmp_path, "agents", "foo", b"dir-bytes\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "cleanup_flat"
    assert rows[0].flat_dirty is False


def test_classify_flat_plus_dir_dirty(tmp_path: Path) -> None:
    """Row 6: flat ✓, dir ✓, lock ✓, dirty → state=refuse_dirty."""
    flat = _write_flat(tmp_path, "agents", "foo", b"flat-bytes\n")
    _write_dir(tmp_path, "agents", "foo", b"dir-bytes\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "refuse_dirty"
    assert rows[0].dir_exists is True


def test_classify_flat_plus_dir_no_lock(tmp_path: Path) -> None:
    """Row 7: flat ✓, dir ✓, lock ✗ → state=skip_manual."""
    _write_flat(tmp_path, "agents", "foo", b"flat\n")
    _write_dir(tmp_path, "agents", "foo", b"dir\n")

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "skip_manual"
    assert "collides" in rows[0].reason or "collision" in rows[0].reason


def test_classify_orphan_lockfile_entry(tmp_path: Path) -> None:
    """Row 8 (extension): flat ✗, dir ✗, lock ✓ → state=skip_orphan."""
    (tmp_path / ".memtomem").mkdir()
    _add_lock_entry(tmp_path, "agents", "foo")

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    assert rows[0].state == "skip_orphan"


def test_classify_neither_no_rows(tmp_path: Path) -> None:
    """Row 9 (extension): flat ✗, dir ✗, lock ✗ → no rows."""
    (tmp_path / ".memtomem").mkdir()

    rows = classify_migrate(tmp_path)

    assert rows == []


def test_classify_skills_returns_empty(tmp_path: Path) -> None:
    """Skills are always dir layout — classification short-circuits."""
    rows = classify_migrate(tmp_path, asset_type="skills")
    assert rows == []


def test_classify_skills_with_name_returns_empty(tmp_path: Path) -> None:
    rows = classify_migrate(tmp_path, asset_type="skills", name="foo")
    assert rows == []


def test_classify_invalid_asset_type_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="invalid asset_type"):
        classify_migrate(tmp_path, asset_type="bogus")


def test_classify_name_without_type_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="name requires asset_type"):
        classify_migrate(tmp_path, name="foo")


def test_classify_invalid_name_raises(tmp_path: Path) -> None:
    with pytest.raises(InvalidNameError):
        classify_migrate(tmp_path, asset_type="agents", name="../etc/passwd")


def test_classify_filters_to_named_asset(tmp_path: Path) -> None:
    _write_flat(tmp_path, "agents", "foo", b"a\n")
    _write_flat(tmp_path, "agents", "bar", b"b\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _add_lock_entry(tmp_path, "agents", "bar")

    rows = classify_migrate(tmp_path, asset_type="agents", name="foo")

    assert len(rows) == 1
    assert rows[0].name == "foo"


def test_classify_unknown_named_asset_returns_empty(tmp_path: Path) -> None:
    rows = classify_migrate(tmp_path, asset_type="agents", name="missing")
    assert rows == []


def test_classify_iterates_lockfile_union_disk(tmp_path: Path) -> None:
    """Ensure both lockfile-only and disk-only assets surface."""
    # disk-only (manual flat)
    _write_flat(tmp_path, "agents", "manual", b"a\n")
    # lockfile-only (orphan)
    _add_lock_entry(tmp_path, "agents", "ghost")

    rows = classify_migrate(tmp_path)
    states = {(r.name, r.state) for r in rows}

    assert ("manual", "skip_manual") in states
    assert ("ghost", "skip_orphan") in states


# ── migrate_one execution ────────────────────────────────────────────────


def test_migrate_one_atomic_rename_clean(tmp_path: Path) -> None:
    """state=migrate clean: flat → dir/agent.md, flat removed.

    Symmetric assertion (positive + negative markers per
    ``feedback_pin_invert_symmetric_assertion``):
    POSITIVE — dir/agent.md exists with the original bytes.
    NEGATIVE — flat path is gone.
    """
    flat = _write_flat(tmp_path, "agents", "foo", b"agent body\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "migrate"
    result = migrate_one(tmp_path, rows[0], force=False)

    target = tmp_path / ".memtomem" / "agents" / "foo" / "agent.md"
    # POSITIVE
    assert target.is_file()
    assert target.read_bytes() == b"agent body\n"
    # NEGATIVE
    assert not flat.exists()
    assert result.ok is True
    assert result.bak_path is None


def test_migrate_one_preserves_installed_at(tmp_path: Path) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    pre_entry = Lockfile.at(tmp_path).read_entry("agents", "foo")
    rows = classify_migrate(tmp_path)
    migrate_one(tmp_path, rows[0], force=False)

    post_entry = Lockfile.at(tmp_path).read_entry("agents", "foo")
    assert post_entry == pre_entry  # unchanged


def test_migrate_one_dirty_no_force_refuses(tmp_path: Path) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)

    rows = classify_migrate(tmp_path)
    result = migrate_one(tmp_path, rows[0], force=False)

    assert result.ok is False
    assert "force" in (result.error or "")
    assert flat.exists()  # unchanged
    assert not (tmp_path / ".memtomem" / "agents" / "foo" / "agent.md").exists()


def test_migrate_one_dirty_force_creates_bak(tmp_path: Path) -> None:
    """Dirty + --force: .bak written, then atomic migrate."""
    flat = _write_flat(tmp_path, "agents", "foo", b"user-edit\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)
    pre_mtime = flat.stat().st_mtime

    rows = classify_migrate(tmp_path)
    result = migrate_one(tmp_path, rows[0], force=True)

    assert result.ok is True
    assert result.bak_path is not None
    bak = result.bak_path
    assert bak.is_file()
    assert bak.read_bytes() == b"user-edit\n"
    # mtime preserved on the bak (shutil.copy2 contract)
    assert abs(bak.stat().st_mtime - pre_mtime) < 0.001
    # Migrated content lands in dir layout with the user's edit (not lost).
    target = tmp_path / ".memtomem" / "agents" / "foo" / "agent.md"
    assert target.read_bytes() == b"user-edit\n"
    assert not flat.exists()


def test_cleanup_flat_clean_preserves_dir(tmp_path: Path) -> None:
    """cleanup_flat clean: dir mtime/content unchanged, flat removed."""
    flat = _write_flat(tmp_path, "agents", "foo", b"flat-bytes\n")
    dir_target = _write_dir(tmp_path, "agents", "foo", b"dir-bytes\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))
    pre_dir_mtime = dir_target.stat().st_mtime
    pre_dir_bytes = dir_target.read_bytes()

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "cleanup_flat"
    result = migrate_one(tmp_path, rows[0], force=False)

    assert result.ok is True
    assert not flat.exists()  # NEGATIVE: flat removed
    # POSITIVE: dir untouched
    assert dir_target.read_bytes() == pre_dir_bytes
    assert dir_target.stat().st_mtime == pre_dir_mtime


def test_cleanup_flat_dirty_force_keeps_dir_writes_bak(tmp_path: Path) -> None:
    """cleanup_flat dirty + force: .bak preserves user edits, dir untouched."""
    flat = _write_flat(tmp_path, "agents", "foo", b"flat-edit\n")
    dir_target = _write_dir(tmp_path, "agents", "foo", b"canonical\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)
    pre_dir_bytes = dir_target.read_bytes()

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "refuse_dirty"  # collision + dirty
    result = migrate_one(tmp_path, rows[0], force=True)

    assert result.ok is True
    assert result.bak_path is not None
    assert result.bak_path.read_bytes() == b"flat-edit\n"
    assert not flat.exists()
    # Dir bytes unchanged — user edits live only in .bak (locked decision #10)
    assert dir_target.read_bytes() == pre_dir_bytes


def test_migrate_one_invalid_name_raises(tmp_path: Path) -> None:
    """Boundary defense: migrate_one re-validates the name."""
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)
    bad_row = MigrateRow(
        asset_type=rows[0].asset_type,
        name="../etc/passwd",
        flat_path=rows[0].flat_path,
        dir_path=rows[0].dir_path,
        flat_exists=rows[0].flat_exists,
        dir_exists=rows[0].dir_exists,
        has_lock_entry=rows[0].has_lock_entry,
        flat_dirty=rows[0].flat_dirty,
        state=rows[0].state,
        reason=rows[0].reason,
    )
    with pytest.raises(InvalidNameError):
        migrate_one(tmp_path, bad_row, force=False)


def test_migrate_one_path_outside_root_returns_error(tmp_path: Path) -> None:
    """Containment check: paths escaping install root are refused."""
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)
    escaping_row = MigrateRow(
        asset_type=rows[0].asset_type,
        name=rows[0].name,
        flat_path=tmp_path.parent / "evil.md",  # outside .memtomem/agents
        dir_path=tmp_path.parent / "evil",
        flat_exists=False,
        dir_exists=False,
        has_lock_entry=True,
        flat_dirty=False,
        state="migrate",
        reason="escaping",
    )
    result = migrate_one(tmp_path, escaping_row, force=False)
    assert result.ok is False
    assert "escapes" in (result.error or "")


def test_migrate_one_noop_no_writes(tmp_path: Path) -> None:
    _write_dir(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "noop"
    pre_lockfile = (tmp_path / ".memtomem" / "lock.json").read_bytes()
    result = migrate_one(tmp_path, rows[0], force=False)

    assert result.ok is True
    # Lockfile unchanged (no rewrite).
    assert (tmp_path / ".memtomem" / "lock.json").read_bytes() == pre_lockfile


# ── CLI integration ──────────────────────────────────────────────────────


def _invoke(args: list[str], project: Path) -> object:
    runner = CliRunner()
    return runner.invoke(context_group, args, catch_exceptions=False, env={"PWD": str(project)})


def test_cli_dry_run_default_no_writes(tmp_path: Path, monkeypatch) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate"])

    assert result.exit_code == 0, result.output
    assert "flat → dir" in result.output
    assert "Run with --apply to execute." in result.output
    # Filesystem unchanged: the flat file still exists.
    assert flat.exists()
    assert not (tmp_path / ".memtomem" / "agents" / "foo" / "agent.md").exists()


def test_cli_apply_yes_migrates(tmp_path: Path, monkeypatch) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--apply", "--yes"])

    assert result.exit_code == 0, result.output
    # POSITIVE
    assert (tmp_path / ".memtomem" / "agents" / "foo" / "agent.md").is_file()
    # NEGATIVE
    assert not flat.exists()


def test_cli_apply_refuses_dirty_no_force(tmp_path: Path, monkeypatch) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--apply", "--yes"])

    assert result.exit_code == 1, result.output
    assert "--force" in result.output
    assert flat.exists()


def test_cli_apply_force_migrates_dirty_with_bak(tmp_path: Path, monkeypatch) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"user-edit\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--apply", "--yes", "--force"])

    assert result.exit_code == 0, result.output
    bak = tmp_path / ".memtomem" / "agents" / "foo.md.bak"
    assert bak.is_file()
    assert bak.read_bytes() == b"user-edit\n"
    target = tmp_path / ".memtomem" / "agents" / "foo" / "agent.md"
    assert target.is_file()
    assert not flat.exists()


def test_cli_skills_explicit_exits_zero(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "skills"])

    assert result.exit_code == 0, result.output
    assert "always directory layout" in result.output


def test_cli_skills_with_name_exits_zero(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "skills", "any"])

    assert result.exit_code == 0
    assert "always directory layout" in result.output


def test_cli_force_without_apply_usage_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--force"])

    assert result.exit_code != 0
    assert "only valid with --apply" in result.output


def test_cli_yes_force_prints_warning(tmp_path: Path, monkeypatch) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"v1\n")
    _add_lock_entry(tmp_path, "agents", "foo")
    _bump_mtime(flat)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--apply", "--yes", "--force"])

    assert result.exit_code == 0
    # Click 8.2 mixes stderr into result.output by default.
    assert "WARNING" in result.output


def test_cli_empty_no_flat_assets(tmp_path: Path, monkeypatch) -> None:
    """Empty project tree → exit 0 with informational message."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate"])

    assert result.exit_code == 0
    assert "No flat-layout assets to migrate." in result.output


def test_cli_batch_mixes_agents_and_commands(tmp_path: Path, monkeypatch) -> None:
    flat_a = _write_flat(tmp_path, "agents", "foo", b"a\n")
    flat_c = _write_flat(tmp_path, "commands", "build", b"c\n")
    installed_a = _add_lock_entry(tmp_path, "agents", "foo")
    installed_c = _add_lock_entry(tmp_path, "commands", "build")
    epoch_a = datetime.fromisoformat(installed_a).timestamp()
    epoch_c = datetime.fromisoformat(installed_c).timestamp()
    os.utime(flat_a, (epoch_a, epoch_a))
    os.utime(flat_c, (epoch_c, epoch_c))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "--apply", "--yes"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / ".memtomem" / "agents" / "foo" / "agent.md").is_file()
    assert (tmp_path / ".memtomem" / "commands" / "build" / "command.md").is_file()
    assert not flat_a.exists()
    assert not flat_c.exists()


def test_cli_targeted_missing_asset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")

    runner = CliRunner()
    result = runner.invoke(context_group, ["migrate", "agents", "missing"])

    assert result.exit_code == 0
    assert "No matching asset" in result.output


# ── corrupt lockfile + race + adjacent-files defensive coverage ──────────


def test_classify_lockfile_entry_missing_installed_at(tmp_path: Path) -> None:
    """Corrupt lockfile entry (no installed_at) is treated as never_installed.

    Mirrors ``dirty.is_asset_dirty`` semantics: a malformed entry must
    NOT silently let migrate proceed with no dirty check. The flat file
    falls through to ``skip_manual`` (manual provenance) instead.
    """
    import json

    _write_flat(tmp_path, "agents", "foo", b"v1\n")
    # Hand-craft a lockfile entry without ``installed_at`` — bypasses
    # ``Lockfile.upsert_entry`` which would have written one.
    lock_path = tmp_path / ".memtomem" / "lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "version": 1,
                "agents": {"foo": {"wiki_commit": "0" * 40}},
            }
        )
    )

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    # No installed_at → entry treated as missing → flat falls into manual
    assert rows[0].state == "skip_manual"
    assert rows[0].has_lock_entry is False


def test_migrate_one_target_appears_mid_execution(tmp_path: Path) -> None:
    """Race between classify and execute: target_file appears, refuse to overwrite.

    Builds a clean classify result (state=migrate, dir absent) and then
    materializes ``dir/agent.md`` before calling ``migrate_one``. ADR-0030 §6
    reclassifies UNDER the canonical lock, so the now flat+dir state is
    re-derived as ``cleanup_flat`` — a mismatch against the planned ``migrate``
    — and the execute path aborts rather than silently overwriting the new
    bytes.
    """
    flat = _write_flat(tmp_path, "agents", "foo", b"flat-bytes\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "migrate"

    # Simulate an external writer creating the target between classify
    # and execute.
    target_dir = tmp_path / ".memtomem" / "agents" / "foo"
    target_dir.mkdir(parents=True)
    target_file = target_dir / "agent.md"
    target_file.write_bytes(b"raced bytes\n")

    result = migrate_one(tmp_path, rows[0], force=False)

    assert result.ok is False
    # Reclassify-under-lock surfaces the layout change (migrate → cleanup_flat).
    assert "changed under lock" in (result.error or "")
    # Raced bytes preserved (NOT overwritten by flat content).
    assert target_file.read_bytes() == b"raced bytes\n"
    # Flat preserved too (operation atomic — either both move or neither).
    assert flat.read_bytes() == b"flat-bytes\n"


def test_migrate_one_keeps_unrelated_dir_contents(tmp_path: Path) -> None:
    """Empty target dir with unrelated siblings is fine; non-target files survive.

    Edge case: ``target_dir`` already exists (e.g. partial install left
    ``scripts/`` or other extras) but does not contain ``agent.md`` /
    ``command.md``. Migration should proceed and leave the unrelated
    files untouched — only the asset manifest file is created.
    """
    flat = _write_flat(tmp_path, "agents", "foo", b"agent body\n")
    installed_at = _add_lock_entry(tmp_path, "agents", "foo")
    epoch = datetime.fromisoformat(installed_at).timestamp()
    os.utime(flat, (epoch, epoch))

    # Pre-create the dir with a sibling file (simulates a previous
    # partial install / user-created scaffolding).
    target_dir = tmp_path / ".memtomem" / "agents" / "foo"
    target_dir.mkdir(parents=True)
    sibling = target_dir / "scripts" / "helper.sh"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(b"#!/bin/sh\necho hi\n")
    pre_sibling_bytes = sibling.read_bytes()
    pre_sibling_mtime = sibling.stat().st_mtime

    rows = classify_migrate(tmp_path)
    assert rows[0].state == "migrate"
    result = migrate_one(tmp_path, rows[0], force=False)

    assert result.ok is True
    # Asset manifest landed
    assert (target_dir / "agent.md").read_bytes() == b"agent body\n"
    # Unrelated sibling untouched
    assert sibling.read_bytes() == pre_sibling_bytes
    assert sibling.stat().st_mtime == pre_sibling_mtime
    # Flat removed
    assert not flat.exists()


# ── PR-E4: scope-tier migration (17-row smoke matrix) ────────────────


_MANIFEST_NAME = {"agents": "agent.md", "commands": "command.md", "skills": "SKILL.md"}
_RUNTIME_REL = {
    "agents": {
        "claude": ".claude/agents",
        "gemini": ".gemini/agents",
        "codex": ".codex/agents",
    },
    "commands": {
        "claude": ".claude/commands",
        "gemini": ".gemini/commands",
        # Codex has no project-tier commands fan-out (RUNTIME_FANOUT_TABLE
        # returns NO_FANOUT for project_shared/local), but the key exists
        # so the user-tier path can still seed for the codex regression.
        "codex": ".codex/prompts",
    },
    "skills": {
        "claude": ".claude/skills",
        "gemini": ".gemini/skills",
        # Codex skills live under the vendor-neutral Agent Skills path,
        # kimi under .kimi/ (project) — mirrored from RUNTIME_FANOUT_TABLE so
        # the divergence-guard tests can exercise non-claude skill runtimes.
        "codex": ".agents/skills",
        "kimi": ".kimi/skills",
    },
}

# User-scope overrides where the home-dir layout differs from the
# project-relative convention — kimi's user home is the Kimi Code v0.1.0
# ``~/.kimi-code`` layout (RUNTIME_FANOUT_TABLE), while project fan-out
# keeps the ``.kimi/`` project-dir convention.
_RUNTIME_REL_USER_OVERRIDE: dict[str, dict[str, str]] = {
    "skills": {"kimi": ".kimi-code/skills"},
    "agents": {"kimi": ".kimi-code/agents"},
}
_AGENT_BODY_CLEAN = "---\nname: foo\ndescription: a clean test agent\n---\n\nhello world\n"
_COMMAND_BODY_CLEAN = "---\nname: foo\ndescription: a clean test command\n---\n\nhello $ARGUMENTS\n"
_SKILL_BODY_CLEAN = "---\nname: foo\ndescription: a clean test skill\n---\n\nhello\n"
_BODY_CLEAN = {
    "agents": _AGENT_BODY_CLEAN,
    "commands": _COMMAND_BODY_CLEAN,
    "skills": _SKILL_BODY_CLEAN,
}
_SECRET_LITERAL = "AKIA1234567890ABCDEF"  # AWS-key shape — caught by privacy.enforce_write_guard
_AGENT_BODY_SECRET = "---\nname: foo\ndescription: leaks\n---\n\napi_key=" + _SECRET_LITERAL + "\n"


@pytest.fixture
def scope_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Project root + monkeypatched HOME for cross-scope migration tests.

    Layout:

    - ``project_root`` = ``tmp_path / "proj"`` (with ``.git`` so the CLI's
      ``_find_project_root`` walker picks it up).
    - ``user_home`` = ``tmp_path / "home"`` — both ``HOME`` and
      ``USERPROFILE`` are monkeypatched to this path so
      ``canonical_artifact_dir(scope="user")`` and the user-tier runtime
      fan-out (``~/.claude/...``) resolve under it
      (``feedback_path_home_cross_platform.md``).
    - cwd is set to ``project_root`` so the CLI walker terminates there.

    Returns a dict the test functions index for the four useful paths.
    """
    project_root = tmp_path / "proj"
    project_root.mkdir()
    (project_root / ".git").mkdir()
    user_home = tmp_path / "home"
    user_home.mkdir()
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("USERPROFILE", str(user_home))
    monkeypatch.chdir(project_root)
    return {"project_root": project_root, "user_home": user_home}


def _canonical_root_for(layout: dict[str, Path], kind: str, scope: str) -> Path:
    """Mirror ``canonical_artifact_dir`` using the fixture paths."""
    if scope == "user":
        return layout["user_home"] / ".memtomem" / kind
    if scope == "project_shared":
        return layout["project_root"] / ".memtomem" / kind
    if scope == "project_local":
        return layout["project_root"] / ".memtomem" / f"{kind}.local"
    raise ValueError(f"unknown scope: {scope}")


def _write_canonical_dir(
    layout: dict[str, Path], kind: str, scope: str, name: str, body: str
) -> Path:
    """Write a dir-layout canonical artifact and return the manifest path."""
    root = _canonical_root_for(layout, kind, scope)
    manifest_dir = root / name
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest = manifest_dir / _MANIFEST_NAME[kind]
    manifest.write_text(body, encoding="utf-8")
    return manifest


# Per-(kind, runtime) file suffix for non-skill runtime artifacts.
# Mirrors the production table in
# ``memtomem.context.migrate._NON_SKILL_FANOUT_SUFFIX`` so the test
# helpers seed the same on-disk shape the production generators write.
# Parity is locked by ``test_e4_runtime_suffix_parity_with_generators``.
_RUNTIME_SUFFIX: dict[str, dict[str, str]] = {
    "agents": {"claude": ".md", "gemini": ".md", "codex": ".toml"},
    "commands": {"claude": ".md", "gemini": ".toml", "codex": ".md"},
}


def _runtime_fanout_path(
    layout: dict[str, Path], kind: str, runtime: str, scope: str, name: str
) -> Path:
    """Compute the runtime fan-out file/dir path for a given (kind, runtime, scope, name)."""
    rel = _RUNTIME_REL[kind][runtime]
    if scope == "user":
        rel = _RUNTIME_REL_USER_OVERRIDE.get(kind, {}).get(runtime, rel)
        base = layout["user_home"] / rel
    elif scope == "project_shared":
        base = layout["project_root"] / rel
    else:
        raise ValueError(f"runtime fan-out not defined for scope={scope!r}")
    if kind == "skills":
        return base / name
    suffix = _RUNTIME_SUFFIX[kind].get(runtime, ".md")
    return base / f"{name}{suffix}"


def _seed_runtime_fanout(
    layout: dict[str, Path],
    kind: str,
    scope: str,
    name: str,
    body: str,
    *,
    runtimes: tuple[str, ...] = ("claude", "gemini"),
) -> list[Path]:
    """Pre-seed runtime fan-out targets so the migrate cleanup path has something to remove."""
    seeded: list[Path] = []
    for runtime in runtimes:
        target = _runtime_fanout_path(layout, kind, runtime, scope, name)
        if kind == "skills":
            target.mkdir(parents=True, exist_ok=True)
            (target / _MANIFEST_NAME[kind]).write_text(body, encoding="utf-8")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        seeded.append(target)
    return seeded


def _invoke_migrate(args: list[str]) -> object:
    """Click runner shorthand. ``catch_exceptions=False`` lets test failures surface."""
    return CliRunner().invoke(context_group, args, catch_exceptions=False)


def _migrate_args(
    kind: str,
    name: str,
    *,
    from_scope: str | None,
    to_scope: str,
    apply_: bool = True,
    confirm_project_shared: bool = False,
    yes: bool = True,
) -> list[str]:
    args: list[str] = ["migrate", kind, name, "--to", to_scope]
    if from_scope is not None:
        args.extend(["--from", from_scope])
    if apply_:
        args.append("--apply")
    if confirm_project_shared:
        args.append("--confirm-project-shared")
    if yes:
        args.append("--yes")
    return args


# ── Rows 1–10: per-(kind, transition) basic moves ────────────────────


def test_e4_row1_agents_user_to_project_shared_clean(scope_layout):
    """Row 1: agents user→project_shared clean — canonical at dst, src removed."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo" / "agent.md"
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not src.exists()
    assert not src.parent.exists()


def test_e4_row2_agents_user_to_project_shared_secret_blocks(scope_layout):
    """Row 2: secret on the wire to project_shared — Gate A raises, src untouched."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_SECRET)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "Gate A" in result.output
    # POSITIVE: src restored
    assert src.is_file()
    assert src.read_text(encoding="utf-8") == _AGENT_BODY_SECRET
    # NEGATIVE: dst absent
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    assert not (dst_root / "foo").exists()
    # Staging cleaned (no .migrate-foo-* leftover under dst.parent)
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))


def test_e4_row3_agents_user_to_project_local_clean(scope_layout):
    """Row 3: agents user→project_local clean — canonical at draft tier, src removed."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "agents", "project_local") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()


def test_e4_row4_agents_project_shared_to_user_clean(scope_layout):
    """Row 4: agents project_shared→user clean — canonical at user, src removed.

    Also pins runtime fan-out cleanup at the source scope: a stale
    ``<proj>/.claude/agents/foo.md`` seeded before migrate is removed
    afterward.
    """
    src = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    seeded = _seed_runtime_fanout(
        scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN
    )

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="user")
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "agents", "user") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()
    # Stale fan-out removed
    for path in seeded:
        assert not path.exists(), f"expected stale fan-out cleaned: {path}"


def test_e4_row5_agents_project_local_to_project_shared_clean(scope_layout):
    """Row 5: agents project_local→project_shared clean — promote draft to shared."""
    src = _write_canonical_dir(scope_layout, "agents", "project_local", "foo", _AGENT_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="project_local",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output
    dst = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()


def test_e4_row6_agents_project_shared_to_project_local_clean(scope_layout):
    """Row 6: agents project_shared→project_local — demote, fan-out dropped."""
    src = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    seeded = _seed_runtime_fanout(
        scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN
    )

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output
    dst = _canonical_root_for(scope_layout, "agents", "project_local") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()
    for path in seeded:
        assert not path.exists(), f"expected stale fan-out cleaned on demote: {path}"


def test_e4_row7_commands_user_to_project_shared_clean(scope_layout):
    """Row 7: parallel of row 1 for commands."""
    src = _write_canonical_dir(scope_layout, "commands", "user", "build", _COMMAND_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args(
            "commands",
            "build",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output
    dst = _canonical_root_for(scope_layout, "commands", "project_shared") / "build" / "command.md"
    assert dst.is_file()
    assert not src.exists()


def test_e4_row8_commands_project_local_to_user_clean(scope_layout):
    """Row 8: commands project_local→user clean."""
    src = _write_canonical_dir(
        scope_layout, "commands", "project_local", "build", _COMMAND_BODY_CLEAN
    )

    result = _invoke_migrate(
        _migrate_args("commands", "build", from_scope="project_local", to_scope="user")
    )
    assert result.exit_code == 0, result.output
    dst = _canonical_root_for(scope_layout, "commands", "user") / "build" / "command.md"
    assert dst.is_file()
    assert not src.exists()


def test_e4_row9_skills_user_to_project_shared_clean(scope_layout):
    """Row 9: skills user→project_shared — canonical moves; user-tier fan-out cleaned.

    Pre-seeds ``~/.claude/skills/foo/`` (user-tier fan-out per ADR-0011
    runtime table) and verifies it is removed after migrate. ADR-0011
    correction: skills `project_shared` IS a fan-out target (only
    `project_local` is NO_FANOUT) — see plan review feedback.
    """
    src = _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    seeded = _seed_runtime_fanout(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args(
            "skills",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "skills", "project_shared") / "foo" / "SKILL.md"
    assert dst.is_file()
    assert not src.exists()
    # User-tier fan-out cleaned (rmtree-d skill dir).
    for path in seeded:
        assert not path.exists(), f"expected user-tier skill fan-out cleaned: {path}"


def test_e4_row10_skills_project_shared_to_project_local_clean(scope_layout):
    """Row 10: skills project_shared→project_local — fan-out drops (project_local NO_FANOUT).

    Project_shared skills DO fan out (``<proj>/.claude/skills/foo/``);
    project_local skills do NOT (ADR-0011 §6 / §3). The demote must
    remove the project-shared fan-out so the runtime stops seeing the
    skill.
    """
    src = _write_canonical_dir(scope_layout, "skills", "project_shared", "foo", _SKILL_BODY_CLEAN)
    seeded = _seed_runtime_fanout(
        scope_layout, "skills", "project_shared", "foo", _SKILL_BODY_CLEAN
    )

    result = _invoke_migrate(
        _migrate_args(
            "skills",
            "foo",
            from_scope="project_shared",
            to_scope="project_local",
        )
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "skills", "project_local") / "foo" / "SKILL.md"
    assert dst.is_file()
    assert not src.exists()
    for path in seeded:
        assert not path.exists(), (
            f"expected project_shared skills fan-out cleaned on demote: {path}"
        )


# ── Rows 11–15: edge cases ───────────────────────────────────────────


def test_e4_row11_exdev_fallback_copytree(scope_layout, monkeypatch):
    """Row 11: EXDEV — the staging rename raises EXDEV; staging falls back to copytree.

    Monkeypatches ``rename_no_replace`` so the CROSS-STORE ``src → staging``
    step hits EXDEV. Since #2313 the fallback then parks the source in a
    holding entry beside itself — a same-parent rename the fake lets through —
    and copies from there, so the source is gone from its canonical path by
    the time the promote runs and the holding entry is what gets removed
    afterwards. The promote is a different function and is unaffected either
    way.
    """
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    real_rename = _real_stage_rename()
    raised: dict[str, bool] = {"once": False}

    def fake_rename(a, b, **kwargs):
        # Only the cross-store staging rename can be EXDEV; the holding
        # rename and its restore are same-parent (#2313), so they pass
        # through or the copy fallback would never be reached.
        if not raised["once"] and _crosses_stores(a, b):
            raised["once"] = True
            import errno as _errno

            raise OSError(_errno.EXDEV, "Cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output
    assert raised["once"], "EXDEV path should have triggered"

    dst = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo" / "agent.md"
    assert dst.is_file()
    assert dst.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # Source cleaned up after EXDEV-fallback copy + promote.
    assert not src.exists()
    assert not src.parent.exists()


def test_e4_row12_idempotent_after_migrate(scope_layout):
    """Row 12: re-running migrate after a successful move is a clear no-op error.

    The "concurrent migrate, same src" thread-race shape collapses to
    "second invocation sees src gone" once the first invocation
    completes. The lock-order test in
    ``test_context_migrate_lock_order.py`` covers true concurrency.
    """
    _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    first = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert first.exit_code == 0, first.output

    second = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert second.exit_code != 0, second.output
    assert "not found at scope='user'" in second.output


def test_e4_row13_inverse_migrate_lock_order_pin(scope_layout):
    """Row 13: deterministic lock-acquire order — sorted by ``str(lock_path)``.

    Asserts the contract directly via ``_acquire_pair_lock`` instead of
    racing two threads (which is harder to make deterministic). The
    threaded deadlock-freedom test lives in
    ``test_context_migrate_lock_order.py``.
    """
    from memtomem.context._atomic import _lock_path_for
    from memtomem.context.migrate import _acquire_pair_lock

    src_dir = _canonical_root_for(scope_layout, "agents", "user") / "foo"
    dst_dir = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo"
    src_dir.parent.mkdir(parents=True, exist_ok=True)
    dst_dir.parent.mkdir(parents=True, exist_ok=True)

    expected_first = min(_lock_path_for(src_dir), _lock_path_for(dst_dir), key=str)

    # Smoke: the helper acquires both locks without deadlock and the
    # sorted order is the documented contract (we do not introspect the
    # internal sequence — taking both locks is sufficient functional
    # evidence; the dedicated lock-order test asserts the order).
    with _acquire_pair_lock(src_dir, dst_dir):
        assert expected_first.parent.is_dir()  # lock parent exists


def test_e4_row14_dry_run_no_mutation(scope_layout):
    """Row 14: dry-run — plan reported, no disk mutation."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            apply_=False,
            yes=False,  # --yes / --force require --apply
            confirm_project_shared=False,
        )
    )
    assert result.exit_code == 0, result.output
    assert "Plan: migrate" in result.output
    assert "Run with --apply" in result.output

    # Filesystem unchanged.
    assert src.is_file()
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    assert not (dst_root / "foo").exists()
    # No staging tmp leftover.
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))


def test_e4_row15_dst_conflict_always_refuses(scope_layout):
    """Row 15: dst already has same name — refuse, even with --force."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    dst_existing = _write_canonical_dir(
        scope_layout, "agents", "project_shared", "foo", "stale dst body\n"
    )

    # With --force: --force is rejected as a usage error in scope-mode.
    forced = _invoke_migrate(
        [
            "migrate",
            "agents",
            "foo",
            "--from",
            "user",
            "--to",
            "project_shared",
            "--apply",
            "--confirm-project-shared",
            "--yes",
            "--force",
        ]
    )
    assert forced.exit_code != 0, forced.output
    assert "--force does not apply" in forced.output

    # Without --force: refuses with a destination-exists message.
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "destination already exists" in result.output

    # Both sides preserved.
    assert src.is_file()
    assert dst_existing.read_text(encoding="utf-8") == "stale dst body\n"


# ── Rows 16–17: memory cross-link delegate ───────────────────────────


def test_e4_row16_memory_dispatch_delegates_to_memory_migrate(monkeypatch, tmp_path):
    """Row 16: ``mm context migrate memory <src> --from --to`` delegates to memory-migrate.

    Verifies dispatch parity by monkeypatching ``_memory_migrate_run``
    and checking it gets called with the same args the public
    ``mm context memory-migrate`` would build (path, from, to, apply,
    yes, confirm_project_shared).
    """
    src = tmp_path / "rule.md"
    src.write_text("## Rule\n\nharmless body\n", encoding="utf-8")

    captured: dict[str, object] = {}

    async def _fake_run(sources, from_scope, to_scope, apply_, yes, confirm_project_shared):
        captured["sources"] = sources
        captured["from_scope"] = from_scope
        captured["to_scope"] = to_scope
        captured["apply_"] = apply_
        captured["yes"] = yes
        captured["confirm_project_shared"] = confirm_project_shared

    monkeypatch.setattr("memtomem.cli.context_cmd._memory_migrate_run", _fake_run)
    monkeypatch.chdir(tmp_path)

    result = _invoke_migrate(
        [
            "migrate",
            "memory",
            str(src),
            "--from",
            "user",
            "--to",
            "project_shared",
            "--apply",
            "--confirm-project-shared",
        ]
    )
    assert result.exit_code == 0, result.output
    # Issue #886: _memory_migrate_run takes a list (glob input support);
    # dispatch wraps a single path in a one-element list for parity with
    # the public ``mm context memory-migrate`` single-file path.
    assert captured["sources"] == [src.resolve()]
    assert captured["from_scope"] == "user"
    assert captured["to_scope"] == "project_shared"
    assert captured["apply_"] is True
    assert captured["confirm_project_shared"] is True


def test_e4_row17_memory_dispatch_validates_inputs(monkeypatch, tmp_path):
    """Row 17: memory dispatch validation — missing flags / non-existent path / same-scope.

    Compresses three negative cases into one row since they share the
    same dispatch helper:

    1. Missing ``--to`` → UsageError.
    2. Non-existent source path → ClickException.
    3. ``--from`` == ``--to`` → ClickException.
    """
    monkeypatch.chdir(tmp_path)

    # 1. Missing --to
    r1 = _invoke_migrate(["migrate", "memory", "/some/path", "--from", "user"])
    assert r1.exit_code != 0
    assert "--from and --to are both required" in r1.output

    # 2. Non-existent source
    r2 = _invoke_migrate(
        [
            "migrate",
            "memory",
            "/this/does/not/exist.md",
            "--from",
            "user",
            "--to",
            "project_shared",
            "--apply",
            "--confirm-project-shared",
        ]
    )
    assert r2.exit_code != 0
    assert "does not exist" in r2.output

    # 3. --from == --to
    src = tmp_path / "rule.md"
    src.write_text("body\n", encoding="utf-8")
    r3 = _invoke_migrate(
        [
            "migrate",
            "memory",
            str(src),
            "--from",
            "user",
            "--to",
            "user",
            "--apply",
        ]
    )
    assert r3.exit_code != 0
    assert "must differ" in r3.output


# ── PR-E4 review fold: unreadable canonical cannot bypass Gate A ─────


def test_e4_unreadable_canonical_blocks_project_shared_promotion(scope_layout, monkeypatch):
    """Pre-fold this branch passed: ``_stage_move`` renames a chmod-000
    file into staging without reading it, then ``scan_artifact_tree``
    treated the read failure as ``pass`` (conflated with binary), and
    the secret-bearing file got promoted into the git-tracked
    ``project_shared`` tier with Gate A never inspecting it.

    Pin: ``OSError`` on the staging-side read raises a
    ``ClickException``, ``migrate_scope``'s rollback puts src back, and
    the project_shared destination stays empty. Uses a monkeypatched
    ``Path.read_text`` to simulate the unreadable file portably — real
    ``chmod 000`` works on POSIX but is meaningless on Windows, and the
    monkeypatch exercises the same ``OSError`` branch in both.
    """
    src = _write_canonical_dir(scope_layout, "agents", "user", "leak", _AGENT_BODY_SECRET)

    real_read_bytes = Path.read_bytes

    def explode_on_staged_read(self: Path, *args: object, **kwargs: object) -> bytes:
        # The scan walks staging at <dst.parent>/.migrate-leak-<pid>-<rand>.tmp/.
        # Match by name + the staging suffix marker so unrelated reads
        # (CLI bootstrap, config loading) are unaffected.
        if self.name == "agent.md" and ".migrate-leak-" in str(self.parent):
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_bytes(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_bytes", explode_on_staged_read)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "leak",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    # Fail-loud message specifics — never echo the secret bytes.
    assert "cannot read" in result.output
    assert _SECRET_LITERAL not in result.output
    # POSITIVE: src restored bytes-identical to the pre-migrate state.
    assert src.is_file()
    assert src.read_text(encoding="utf-8") == _AGENT_BODY_SECRET
    # NEGATIVE: dst absent and no staging tmp left behind.
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    assert not (dst_root / "leak").exists()
    assert not list(dst_root.glob(".migrate-leak-*.tmp"))


# ── PR-E4 Codex review fold #2: EXDEV + Gate A combined path ─────────


def test_e4_exdev_then_gate_a_blocks_src_restored(scope_layout, monkeypatch):
    """Codex review #2 — EXDEV-fallback path must roll back cleanly when
    Gate A then blocks. Combines two branches that Row 11 (clean EXDEV)
    and Row 2 (same-FS Gate A block) cover separately:

    1. The cross-store staging rename raises EXDEV → ``_stage_move`` parks
       the source in a holding entry beside itself and copies THAT into
       staging (#2313).
    2. Gate A scans staging, finds the secret, raises ClickException.
    3. ``except BaseException`` rollback: the source path is free, so the
       holding entry is renamed back onto it and the destination-side copy,
       now provably redundant, is dropped.

    Pin: src is byte-identical to the pre-migrate state, dst absent,
    no leftover in EITHER store, exit non-zero. The byte-identity is what it
    was before — the difference is that it is now reached by renaming the
    original back rather than by never having moved it.
    """
    import errno as _errno

    src = _write_canonical_dir(scope_layout, "agents", "user", "leak", _AGENT_BODY_SECRET)
    real_rename = _real_stage_rename()
    raised: dict[str, bool] = {"once": False}

    def fake_rename(a, b, **kwargs):
        # Trigger EXDEV on the FIRST staging rename (the src→staging
        # step inside _stage_move). Subsequent renames (none expected
        # in this path because Gate A blocks before _promote_move) go
        # through.
        if not raised["once"]:
            raised["once"] = True
            raise OSError(_errno.EXDEV, "Cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "leak",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "Gate A" in result.output
    assert raised["once"], "EXDEV branch should have triggered"

    # POSITIVE: src is back, byte for byte. Since #2313 the EXDEV path DOES
    # consume it — into a holding entry — so this is the rollback's rename-back
    # having succeeded, not the source having stayed put.
    assert src.is_file()
    assert src.read_text(encoding="utf-8") == _AGENT_BODY_SECRET
    # NEGATIVE: dst absent + no staging tmp leftover (rollback dropped it).
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    assert not (dst_root / "leak").exists()
    assert not list(dst_root.glob(".migrate-leak-*.tmp"))


# ── PR-E4 Codex review fold #1: rollback rename-back failure ─────────


def test_e4_rollback_rename_back_failure_preserves_staging(scope_layout, monkeypatch, caplog):
    """Codex review #1 — when the rollback rename-back fails, staging is
    the only surviving copy of the user's bytes; do NOT delete it.

    Setup: clean canonical at user-tier, Gate A would block (secret),
    and the rename-back is monkeypatched to raise ``OSError``. Gate A
    blocks before ``_promote_move`` runs, so the rename-back is the only
    call this fake has to let through or trip (#2312 moved it off
    ``os.replace``; #2313 moved it into ``migrate._restore_source``, so
    the seam is migrate's binding — shared with the FORWARD staging
    rename, which is why the fake is keyed on the destination being the
    source path rather than on being the first call).

    Pin: error logged with the staging path, staging dir is NOT
    deleted, exit non-zero. Pre-fix the cleanup branch unconditionally
    deleted staging → user data lost.
    """
    import logging as _logging

    from memtomem.context import migrate as migrate_mod

    src = _write_canonical_dir(scope_layout, "agents", "user", "leak", _AGENT_BODY_SECRET)
    real_rename = migrate_mod.rename_no_replace
    rename_back_calls: list[tuple[Path, Path]] = []

    def fake_rename(a, b, **kwargs):
        # Trip the rename-back — the call whose DESTINATION is the canonical
        # artifact — and let the forward staging rename through untouched.
        # ``src`` is the manifest inside the dir-layout canonical, so the
        # artifact itself is its parent.
        if Path(b) == src.parent:
            rename_back_calls.append((Path(a), Path(b)))
            raise OSError(13, "Permission denied", str(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr(migrate_mod, "rename_no_replace", fake_rename)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "leak",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    # The Gate A block is the cause, not the report: the source was not put
    # back, so the CLI shows the partial move and names staging (#3619).
    assert "could not confirm that the source was restored" in result.output, result.output
    assert "is the entry this transfer created" in result.output, result.output
    assert ".migrate-leak-" in result.output, result.output
    # The Gate A path raised first; rollback hit the os.replace failure.
    assert rename_back_calls, "rollback rename-back should have been attempted"

    # POSITIVE: ERROR logged pointing at the surviving staging path so
    # the user can recover manually.
    assert any(
        "rename-back failed" in r.getMessage() and ".migrate-leak-" in r.getMessage()
        for r in caplog.records
    ), [r.getMessage() for r in caplog.records]

    # POSITIVE: staging dir survives (the only copy of the bytes).
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    surviving = list(dst_root.glob(".migrate-leak-*.tmp"))
    assert len(surviving) == 1, surviving
    # Bytes inside staging are byte-identical to the original src
    # (it was renamed, not rewritten).
    surviving_manifest = surviving[0] / "agent.md"
    assert surviving_manifest.is_file()
    assert surviving_manifest.read_text(encoding="utf-8") == _AGENT_BODY_SECRET

    # NEGATIVE: src is gone (consumed by the initial os.rename); dst
    # never landed.
    assert not src.exists()
    assert not (dst_root / "leak").exists()


# ── PR-E4 Codex re-review fold: src reappears via external race ──────


def test_e4_rollback_src_reappears_preserves_staging(scope_layout, monkeypatch, caplog):
    """Codex re-review fold — when ``src_path`` reappears during apply
    (an external writer outside our sidecar lock — e.g.,
    ``mm context install`` running in parallel, a user manually
    recreating the canonical), the rollback must NOT silently delete
    staging. The new src bytes might be unrelated to ours; staging is
    the only verified copy of the original.

    Triggered by monkeypatching ``scan_artifact_tree`` in the
    ``transfer`` module (the scope-move orchestration lives there since
    ADR-0023; ``migrate_scope`` delegates) so that BEFORE Gate A would
    block, the racer recreates ``src_path`` with different bytes. Then
    Gate A blocks, rollback enters the ``src_path.exists()`` branch,
    logs ERROR, and preserves staging.

    Pin (Codex re-review):
      * src reappeared bytes are preserved verbatim — rollback does
        not overwrite them.
      * staging directory survives — original bytes recoverable.
      * ERROR log includes the "reappeared" marker naming src, and the
        surviving copy is named by the probe line that follows. The
        reappeared arm used to name the copy itself, off a path it had
        not looked at since before the apply (#2327); the recovery
        path is still named, one line further down and only when it is
        really there.
    """
    import logging as _logging

    src = _write_canonical_dir(scope_layout, "agents", "user", "leak", _AGENT_BODY_SECRET)

    from memtomem.context import transfer as transfer_mod

    real_scan = transfer_mod.scan_artifact_tree
    racer_bytes = "racer wrote different bytes\n"

    def fake_scan_with_racer(*args, **kwargs):
        # Recreate src with different bytes BEFORE the scan returns.
        # The scan itself runs against staging — Gate A will block on
        # the original secret. By the time rollback runs, src exists
        # again from the racer's write.
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(racer_bytes, encoding="utf-8")
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(transfer_mod, "scan_artifact_tree", fake_scan_with_racer)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "leak",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    # The Gate A block is the cause, not the report: the source was not put
    # back, so the CLI shows the partial move and names staging (#3619).
    assert "could not confirm that the source was restored" in result.output, result.output
    assert "is the entry this transfer created" in result.output, result.output
    assert ".migrate-leak-" in result.output, result.output

    # POSITIVE: ERROR logged with the "reappeared" marker, naming the
    # canonical path that came back (``src`` is this artifact's manifest, the
    # engine works on the directory around it).
    messages = [r.getMessage() for r in caplog.records]
    assert any("reappeared during apply" in m and str(src.parent) in m for m in messages), messages

    # POSITIVE: racer bytes preserved at src (not overwritten by rollback).
    assert src.is_file()
    assert src.read_text(encoding="utf-8") == racer_bytes

    # POSITIVE: staging dir survives with the ORIGINAL secret-bearing bytes.
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    surviving = list(dst_root.glob(".migrate-leak-*.tmp"))
    assert len(surviving) == 1, surviving
    surviving_manifest = surviving[0] / "agent.md"
    assert surviving_manifest.is_file()
    assert surviving_manifest.read_text(encoding="utf-8") == _AGENT_BODY_SECRET

    # POSITIVE: ...and it is NAMED, by a line written from a probe of that
    # exact path. Same-FS, so staging is the one and only copy and the count
    # says so.
    assert any("1 surviving copy: " + str(surviving[0]) in m for m in messages), messages

    # NEGATIVE: dst never landed.
    assert not (dst_root / "leak").exists()


# ── #895 P2 review #2: per-runtime fan-out suffix cleanup ────────────


def test_e4_runtime_suffix_parity_with_generators():
    """Pin: migrate's cleanup suffix table matches the generator tables.

    A future runtime addition that writes a new file format must update
    both the generator's per-runtime suffix dict AND the cleanup table
    in :mod:`memtomem.context.migrate`. This test fails immediately if
    they drift, preventing a repeat of the Gemini-commands ``.toml``
    leak (#895 P2 review #2) where the cleanup hardcoded ``.md`` and
    silently orphaned ``.gemini/commands/<name>.toml`` after a scope
    move.
    """
    from memtomem.context.agents import _AGENT_RUNTIME_SUFFIX
    from memtomem.context.commands import _COMMAND_RUNTIME_SUFFIX
    from memtomem.context.migrate import _NON_SKILL_FANOUT_SUFFIX

    assert _NON_SKILL_FANOUT_SUFFIX["agents"] == _AGENT_RUNTIME_SUFFIX
    assert _NON_SKILL_FANOUT_SUFFIX["commands"] == _COMMAND_RUNTIME_SUFFIX


def test_e4_gemini_commands_toml_cleanup_on_migrate(scope_layout):
    """#895 P2 review #2: ``mm context migrate commands foo --from
    project_shared --to user`` must remove ``.gemini/commands/foo.toml``,
    not leave it as an orphan after the canonical move.

    Pre-fix, the cleanup probed ``.gemini/commands/foo.md`` (always
    absent because Gemini writes TOML), so the ``.toml`` survived and
    Gemini could still discover/run the moved-away command at the old
    scope.
    """
    src = _write_canonical_dir(
        scope_layout, "commands", "project_shared", "foo", _COMMAND_BODY_CLEAN
    )
    # Seed both runtimes at the source scope — claude with .md (the
    # existing test path), gemini with .toml (the regression target).
    seeded_claude = _seed_runtime_fanout(
        scope_layout,
        "commands",
        "project_shared",
        "foo",
        _COMMAND_BODY_CLEAN,
        runtimes=("claude",),
    )
    seeded_gemini = _seed_runtime_fanout(
        scope_layout,
        "commands",
        "project_shared",
        "foo",
        _COMMAND_BODY_CLEAN,
        runtimes=("gemini",),
    )
    # Sanity: the seed actually placed a ``.toml`` for gemini.
    assert seeded_gemini[0].suffix == ".toml", seeded_gemini

    result = _invoke_migrate(
        _migrate_args("commands", "foo", from_scope="project_shared", to_scope="user")
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "commands", "user") / "foo" / "command.md"
    assert dst.is_file()
    assert not src.exists()
    # POSITIVE pins: BOTH runtimes' stale fan-out cleaned, not just claude.
    for path in seeded_claude + seeded_gemini:
        assert not path.exists(), f"expected stale fan-out cleaned: {path}"


def test_e4_migrate_to_project_local_appends_gitignore_marker(scope_layout):
    """#895 P2 review #3: ``--to project_local --apply`` must append the
    project_local block to ``.gitignore`` so the new local-draft tier
    is not visible to ``git status``.

    Pre-fix, only ``mm context init --scope project_local`` appended the
    marker; users who landed on project_local first via migrate ended up
    with ``.memtomem/agents.local/foo/`` tracked by git.
    """
    from memtomem.cli.context_cmd import _GITIGNORE_MARKER, _GITIGNORE_PATTERNS

    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    gi = scope_layout["project_root"] / ".gitignore"
    assert not gi.exists()  # baseline — no marker yet

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "agents", "project_local") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()
    # POSITIVE pins: marker + both glob patterns now on disk.
    text = gi.read_text(encoding="utf-8")
    assert _GITIGNORE_MARKER in text
    for pat in _GITIGNORE_PATTERNS:
        assert pat in text


def test_e4_migrate_to_project_local_gitignore_is_idempotent(scope_layout):
    """Second migrate to project_local with an existing marker must NOT
    duplicate the block. Mirrors the ``mm context init`` idempotency
    guarantee — the marker comment line is the dedup key.
    """
    from memtomem.cli.context_cmd import _GITIGNORE_MARKER

    # Pre-seed the marker as ``init`` would have done.
    gi = scope_layout["project_root"] / ".gitignore"
    gi.write_text(f"# pre-existing user content\n\n{_GITIGNORE_MARKER}\n.memtomem/*.local/\n")
    before = gi.read_text(encoding="utf-8")

    _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    after = gi.read_text(encoding="utf-8")
    # Single occurrence of the marker — no duplicate block appended.
    assert after.count(_GITIGNORE_MARKER) == 1
    assert after == before  # byte-identical


def test_e4_migrate_to_project_shared_does_not_touch_gitignore(scope_layout):
    """Negative pin: a migrate landing in ``project_shared`` (the
    git-tracked tier) must NOT append the project_local block. The
    marker semantic is "this scope is gitignored" — appending on the
    wrong scope would mislead future readers of ``.gitignore``.
    """
    _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    gi = scope_layout["project_root"] / ".gitignore"
    assert not gi.exists()

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output
    # NEGATIVE: .gitignore was never created.
    assert not gi.exists()


def test_e4_migrate_dry_run_does_not_touch_gitignore(scope_layout):
    """Dry-run preview must not mutate ``.gitignore`` either — the
    contract is "no on-disk writes without ``--apply``".
    """
    _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    gi = scope_layout["project_root"] / ".gitignore"

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_local",
            apply_=False,
            yes=False,  # ``--yes`` is rejected without ``--apply``
        )
    )
    assert result.exit_code == 0, result.output
    assert not gi.exists()


def test_e4_codex_agents_toml_cleanup_on_migrate(scope_layout):
    """Sibling regression: codex agents write ``.toml`` too. The migrate
    cleanup must use the right suffix so a project_shared→user move
    does not leave ``<proj>/.codex/agents/foo.toml`` behind. Adjacent
    bug to the gemini-commands case — same fix table covers both.
    """
    src = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    seeded_codex = _seed_runtime_fanout(
        scope_layout,
        "agents",
        "project_shared",
        "foo",
        _AGENT_BODY_CLEAN,
        runtimes=("codex",),
    )
    assert seeded_codex[0].suffix == ".toml", seeded_codex

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="user")
    )
    assert result.exit_code == 0, result.output

    dst = _canonical_root_for(scope_layout, "agents", "user") / "foo" / "agent.md"
    assert dst.is_file()
    assert not src.exists()
    for path in seeded_codex:
        assert not path.exists(), f"expected stale codex fan-out cleaned: {path}"


# ── #895 P2 review #5: EXDEV cleanup failure must not report success ─


def test_e4_exdev_src_cleanup_failure_raises_partial_error(scope_layout, monkeypatch):
    """#895 P2 review #5: when the EXDEV fallback successfully copies
    src→dst but fails to remove src (e.g. ``shutil.rmtree`` raises
    OSError on the src cleanup), the migrate MUST raise
    ``MigratePartialError`` rather than logging a warning and
    returning ``moved=True``.

    Pre-fix end state on failure: both src and dst canonicals on disk,
    src_scope's runtime fan-out cleaned (it thought the move succeeded),
    so the next ``mm context sync --scope <src_scope>`` recreates fan-out
    at the OLD tier from the stale src. The autodetect sees two
    canonicals and the user has no remediation hint.

    Since #2313 the leftover is the HOLDING entry rather than the canonical
    source: the copy reads a parked entry, so the failure this cell forces is
    the removal of that entry, and the canonical path stays free.
    """
    import errno as _errno
    import shutil as shutil_mod

    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    real_rename = _real_stage_rename()
    rename_state: dict[str, int] = {"calls": 0}

    def fake_rename(a, b, **kwargs):
        # EXDEV on the FIRST staging rename (the src→staging step). Any
        # later one is allowed through so the copy lands at dst.
        rename_state["calls"] += 1
        if rename_state["calls"] == 1:
            raise OSError(_errno.EXDEV, "Cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    real_rmtree = shutil_mod.rmtree

    def fake_rmtree(path, *args, **kwargs):
        # Refuse to remove the HOLDING entry the source was parked in — the
        # post-promote removal's target since #2313. Everything else (staging
        # cleanup paths, runtime fan-out cleanup) still works.
        target = Path(path)
        if target.parent == src.parent.parent and target.name.startswith(".migrate-foo-"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)
    monkeypatch.setattr("memtomem.context.transfer.shutil.rmtree", fake_rmtree)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )

    # POSITIVE: exit non-zero with a clear partial-failure message.
    assert result.exit_code != 0, result.output
    assert "canonical copied to" in result.output
    assert "failed to remove stale source" in result.output
    assert "Remove" in result.output and "manually" in result.output
    # Recovery hint must steer the user away from the dangerous
    # ``mm context sync --scope <src_scope>`` re-run.
    assert "do NOT run" in result.output

    # POSITIVE: the destination canonical and a source-side HOLDING copy
    # both exist — the documented bad state, restated for #2313: what
    # survives on the source side carries an internal name, so the canonical
    # path is free and this is not "two canonicals".
    assert not src.exists()
    assert not src.parent.exists()
    leftovers = list(src.parent.parent.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    assert (leftovers[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert "Both canonicals" not in result.output
    dst = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo" / "agent.md"
    assert dst.is_file()


# ── #895 P2 review #5: project_shared atomicity — no partial fan-out ─


def test_e4_project_shared_blocked_override_leaves_no_partial_fanout_agents(scope_layout):
    """#895 P2 review #5: when ``scope='project_shared'`` and a later
    runtime's vendor override contains a privacy hit, the earlier
    runtimes' writes must NOT have already landed on disk.

    Pre-fix the outer loop wrote claude/foo.md, then gemini's override
    scan raised, leaving partial fan-out. Post-fix the scan runs in
    Phase 1 over every (target, agent) pair before any write, so the
    first block raises with disk untouched.
    """
    # Clean canonical at project_shared.
    _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    # Override for the SECOND runtime in AGENT_GENERATORS iteration order
    # (gemini) carries the secret. Layout per ADR-0008 + override.py:
    # ``.memtomem/agents/foo/overrides/gemini.md``.
    overrides_dir = scope_layout["project_root"] / ".memtomem" / "agents" / "foo" / "overrides"
    overrides_dir.mkdir(parents=True, exist_ok=True)
    (overrides_dir / "gemini.md").write_text(_AGENT_BODY_SECRET, encoding="utf-8")

    # Drive the same sync the CLI invokes. CliRunner indirection isn't
    # required — generate_all_agents is the boundary where the bug lives.
    from memtomem.context.agents import generate_all_agents
    from memtomem.context.privacy_scan import PrivacyBlockedError

    with pytest.raises(PrivacyBlockedError):
        generate_all_agents(scope_layout["project_root"], scope="project_shared")

    # POSITIVE pins: NEITHER runtime's fan-out target exists on disk.
    # Pre-fix, claude/foo.md (first runtime) would be present.
    claude_fanout = scope_layout["project_root"] / ".claude" / "agents" / "foo.md"
    gemini_fanout = scope_layout["project_root"] / ".gemini" / "agents" / "foo.md"
    assert not claude_fanout.exists(), (
        "Phase 1 must catch the blocked override before Phase 2 writes "
        "claude_agents — partial fan-out violates ADR §5 atomicity."
    )
    assert not gemini_fanout.exists()


def test_e4_project_shared_blocked_override_leaves_no_partial_fanout_commands(scope_layout):
    """Sibling of the agents test — same atomicity contract for commands.
    Gemini commands ship as TOML so the override file uses ``.toml``
    (see ``OVERRIDE_FORMATS[("commands", "gemini")]``).
    """
    _write_canonical_dir(scope_layout, "commands", "project_shared", "foo", _COMMAND_BODY_CLEAN)
    overrides_dir = scope_layout["project_root"] / ".memtomem" / "commands" / "foo" / "overrides"
    overrides_dir.mkdir(parents=True, exist_ok=True)
    (overrides_dir / "gemini.toml").write_text(
        f'prompt = "leaks {_SECRET_LITERAL}"\ndescription = "leak"\n',
        encoding="utf-8",
    )

    from memtomem.context.commands import generate_all_commands
    from memtomem.context.privacy_scan import PrivacyBlockedError

    with pytest.raises(PrivacyBlockedError):
        generate_all_commands(scope_layout["project_root"], scope="project_shared")

    claude_fanout = scope_layout["project_root"] / ".claude" / "commands" / "foo.md"
    gemini_fanout = scope_layout["project_root"] / ".gemini" / "commands" / "foo.toml"
    assert not claude_fanout.exists(), (
        "Phase 1 must catch the blocked override before Phase 2 writes "
        "claude_commands — partial fan-out violates ADR §5 atomicity."
    )
    assert not gemini_fanout.exists()


# ── #1247 id 7: EXDEV fallback must not dereference symlinks ─────────


def _exdev_once(monkeypatch) -> dict[str, bool]:
    """Make the first staging rename inside migrate raise EXDEV (Row-11 pattern)."""
    real_rename = _real_stage_rename()
    raised: dict[str, bool] = {"once": False}

    def fake_rename(a, b, **kwargs):
        # Only the cross-store staging rename can be EXDEV; the holding
        # rename and its restore are same-parent (#2313), so they pass
        # through or the copy fallback would never be reached.
        if not raised["once"] and _crosses_stores(a, b):
            raised["once"] = True
            import errno as _errno

            raise OSError(_errno.EXDEV, "Cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)
    return raised


@pytest.mark.requires_symlinks
def test_exdev_symlink_in_skill_tree_stays_a_link(scope_layout, monkeypatch, tmp_path):
    """#1247 id 7: cross-FS staging must mirror the same-FS rename semantics.

    Pre-fix, the EXDEV fallback used ``shutil.copytree`` with the stdlib
    default ``symlinks=False``, dereferencing a resolvable symlink and
    materializing its out-of-tree target bytes into staging — and from
    there into the git-shareable ``.memtomem/`` tier — while the same-FS
    rename path moves the link as a link. This violates the package's own
    no-deref mirror contract (``_atomic.copy_tree_atomic``).
    """
    marker = "OUT_OF_TREE_MARKER_1247_ID7"
    out_of_tree = tmp_path / "outside" / "secret-notes.md"
    out_of_tree.parent.mkdir(parents=True)
    out_of_tree.write_text(marker + "\n", encoding="utf-8")

    src_manifest = _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    (src_manifest.parent / "link.md").symlink_to(out_of_tree)

    raised = _exdev_once(monkeypatch)
    result = _invoke_migrate(
        _migrate_args(
            "skills",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output
    assert raised["once"], "EXDEV path should have triggered"

    dst_dir = _canonical_root_for(scope_layout, "skills", "project_shared") / "foo"
    link = dst_dir / "link.md"
    # POSITIVE: the link survived as a link, still pointing out of tree.
    assert link.is_symlink(), "EXDEV staging dereferenced the symlink"
    assert link.resolve() == out_of_tree.resolve()
    # NEGATIVE: no regular file in the promoted tree carries the target bytes.
    for p in dst_dir.rglob("*"):
        if p.is_file() and not p.is_symlink():
            assert marker not in p.read_text(encoding="utf-8"), (
                f"out-of-tree bytes materialized into {p}"
            )


@pytest.mark.requires_symlinks
def test_exdev_flat_symlink_canonical_stays_a_link(scope_layout, monkeypatch, tmp_path):
    """Flat-artifact sibling of the tree case: ``shutil.copy2`` must not
    follow a symlinked canonical on the EXDEV path (``follow_symlinks=False``
    parity with the rename path, which moves the link itself)."""
    target_body = "---\nname: foo\ndescription: linked agent\n---\n\nlinked body\n"
    out_of_tree = tmp_path / "outside" / "real-agent.md"
    out_of_tree.parent.mkdir(parents=True)
    out_of_tree.write_text(target_body, encoding="utf-8")

    flat_root = _canonical_root_for(scope_layout, "agents", "user")
    flat_root.mkdir(parents=True, exist_ok=True)
    flat = flat_root / "foo.md"
    flat.symlink_to(out_of_tree)

    raised = _exdev_once(monkeypatch)
    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output
    assert raised["once"], "EXDEV path should have triggered"

    dst = _canonical_root_for(scope_layout, "agents", "project_local") / "foo.md"
    # POSITIVE: the moved flat canonical is still a symlink to the same target.
    assert dst.is_symlink(), "EXDEV copy2 materialized the symlinked flat canonical"
    assert dst.resolve() == out_of_tree.resolve()
    # The out-of-tree target itself is untouched.
    assert out_of_tree.read_text(encoding="utf-8") == target_body
    # EXDEV cleanup removed the src link, not the link target.
    assert not flat.exists()


# ── #1247 id 6: fan-out cleanup divergence guard + dry-run preview ───


def _rendered_fanout_bytes(manifest: Path, kind: str, runtime: str) -> bytes:
    """Exactly what sync would write for this canonical at this runtime."""
    if kind == "agents":
        from memtomem.context.agents import AGENT_GENERATORS, parse_canonical_agent

        item = parse_canonical_agent(manifest, layout="dir")
        content, _ = AGENT_GENERATORS[f"{runtime}_agents"].render(item)
    else:
        from memtomem.context.commands import COMMAND_GENERATORS, parse_canonical_command

        item = parse_canonical_command(manifest, layout="dir")
        content, _ = COMMAND_GENERATORS[f"{runtime}_commands"].render(item)
    return content.encode("utf-8")


def test_fanout_diverged_agent_snapshotted_to_bak(scope_layout):
    """#1247 id 6: a runtime-side edit made after the last sync must survive
    the migrate cleanup as a ``.bak`` sibling instead of being destroyed.

    Pre-fix, ``_remove_runtime_fanout_for`` unlinked by name with no
    content check and no backup — the diverged bytes existed nowhere else.
    """
    src = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "agents", "claude", "project_shared", "foo")
    target.parent.mkdir(parents=True, exist_ok=True)
    diverged = _rendered_fanout_bytes(src, "agents", "claude") + b"\n# local runtime edit\n"
    target.write_bytes(diverged)
    # Sibling negative pin: gemini holds EXACTLY what sync wrote — must be
    # removed clean, with no backup.
    in_sync = _runtime_fanout_path(scope_layout, "agents", "gemini", "project_shared", "foo")
    in_sync.parent.mkdir(parents=True, exist_ok=True)
    in_sync.write_bytes(_rendered_fanout_bytes(src, "agents", "gemini"))

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="user")
    )
    assert result.exit_code == 0, result.output

    # POSITIVE: both targets removed; the diverged one left a .bak with
    # the edited bytes.
    assert not target.exists()
    assert not in_sync.exists()
    bak = target.with_name(target.name + ".bak")
    assert bak.is_file(), "diverged fan-out target deleted without a backup"
    assert bak.read_bytes() == diverged
    assert "snapshotted before removal" in result.output
    assert str(bak) in result.output
    # NEGATIVE (pin-and-invert): the in-sync target must NOT leave a .bak.
    assert not in_sync.with_name(in_sync.name + ".bak").exists()


def test_fanout_override_carrying_agent_in_sync_no_bak(scope_layout):
    """A per-vendor override REPLACES the rendered file at sync time
    (ADR-0008 Invariant 4); the divergence check must compare against the
    override bytes — overrides moved with the artifact dir — or every
    override-carrying artifact would false-positive a .bak on migrate."""
    src = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    override = src.parent / "overrides" / "claude.md"
    override.parent.mkdir(parents=True)
    override_body = b"override body: claude-specific\n"
    override.write_bytes(override_body)
    target = _runtime_fanout_path(scope_layout, "agents", "claude", "project_shared", "foo")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(override_body)

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="user")
    )
    assert result.exit_code == 0, result.output

    assert not target.exists()
    # POSITIVE: clean delete — no backup, no divergence warning.
    assert not target.with_name(target.name + ".bak").exists()
    assert "snapshotted before removal" not in result.output


def test_fanout_hand_authored_skill_content_snapshotted(scope_layout):
    """The heaviest id-6 loss path: ``rmtree`` of a skill dir holding files
    sync never wrote. The extra bytes must survive under
    ``<runtime_root>/.bak/<name>/`` — one level down so neither our
    discovery loops (diff/extract: ``<root>/*/SKILL.md``) nor the real
    runtimes can rediscover the stale skill, and extract cannot round-trip
    it back into canonical (#1229's failure mode with a sibling name).
    """
    _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "skills", "claude", "user", "foo")
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(_SKILL_BODY_CLEAN, encoding="utf-8")
    notes = "hand-authored runtime-only notes\n"
    (target / "notes.txt").write_text(notes, encoding="utf-8")

    result = _invoke_migrate(
        _migrate_args(
            "skills",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code == 0, result.output

    assert not target.exists(), "stale runtime skill dir must still be removed"
    bak = target.parent / ".bak" / "foo"
    assert (bak / "notes.txt").read_text(encoding="utf-8") == notes
    assert (bak / "SKILL.md").read_text(encoding="utf-8") == _SKILL_BODY_CLEAN
    # The backup parent holds no SKILL.md itself — single-level discovery
    # (diff, extract, real runtimes) cannot see the snapshot as a skill.
    assert not (target.parent / ".bak" / "SKILL.md").exists()


def test_fanout_diverged_kimi_skill_snapshotted(scope_layout):
    """Non-claude skill runtime coverage (Codex design review): the same
    guard must hold for the kimi fan-out tree."""
    _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "skills", "kimi", "user", "foo")
    target.mkdir(parents=True)
    edited = _SKILL_BODY_CLEAN + "\nkimi-side local edit\n"
    (target / "SKILL.md").write_text(edited, encoding="utf-8")

    result = _invoke_migrate(
        _migrate_args("skills", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    assert not target.exists()
    bak = target.parent / ".bak" / "foo"
    assert (bak / "SKILL.md").read_text(encoding="utf-8") == edited


def test_fanout_exact_skill_copy_removed_without_bak(scope_layout):
    """Negative pin (pin-and-invert): a runtime skill tree that byte-matches
    the canonical is removed with NO backup — the .bak valve is for
    diverged content only, not a tombstone for every migrate."""
    _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "skills", "claude", "user", "foo")
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(_SKILL_BODY_CLEAN, encoding="utf-8")

    result = _invoke_migrate(
        _migrate_args("skills", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    assert not target.exists()
    assert not (target.parent / ".bak").exists()
    assert "snapshotted before removal" not in result.output


def test_fanout_foreign_codex_prompt_left_in_place(scope_layout):
    """``~/.codex/prompts`` is a reserved table row with NO generator —
    sync can never have written there, so a hand-authored prompt that
    happens to share the command's name must survive the migrate, and the
    dry-run preview must not claim it as planned cleanup (Codex design
    review: preview/apply parity). Pre-fix, both halves were wrong: the
    file was deleted, invisibly."""
    _write_canonical_dir(scope_layout, "commands", "user", "foo", _COMMAND_BODY_CLEAN)
    prompt = scope_layout["user_home"] / ".codex" / "prompts" / "foo.md"
    prompt.parent.mkdir(parents=True)
    hand_authored = "# my hand-written codex prompt — not memtomem's\n"
    prompt.write_text(hand_authored, encoding="utf-8")

    preview = _invoke_migrate(
        _migrate_args(
            "commands", "foo", from_scope="user", to_scope="project_local", apply_=False, yes=False
        )
    )
    assert preview.exit_code == 0, preview.output
    # NEGATIVE: not in the planned-cleanup preview.
    assert str(prompt) not in preview.output

    result = _invoke_migrate(
        _migrate_args("commands", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output
    # POSITIVE: the foreign file survived, byte-identical, no .bak churn.
    assert prompt.read_text(encoding="utf-8") == hand_authored
    assert not prompt.with_name("foo.md.bak").exists()


@pytest.mark.requires_symlinks
def test_fanout_symlink_target_left_in_place(scope_layout, tmp_path):
    """A symlinked runtime target is user hand-routing, not sync output
    (generators only ever ``os.replace`` regular files): never deref,
    back up, or remove it. Pre-fix it was unlinked."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    referent = tmp_path / "outside" / "routed-agent.md"
    referent.parent.mkdir(parents=True)
    referent.write_bytes(_rendered_fanout_bytes(src, "agents", "claude"))
    target = _runtime_fanout_path(scope_layout, "agents", "claude", "user", "foo")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(referent)

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    assert target.is_symlink(), "symlinked fan-out target must be left in place"
    assert referent.is_file()
    assert str(target) not in result.output


def test_fanout_dry_run_previews_deletion_half(scope_layout):
    """#1247 id 6: the dry-run plan must show the deletion half of the
    move — pre-fix the fan-out paths were only reported AFTER apply."""
    _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    seeded = _seed_runtime_fanout(
        scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN
    )

    preview = _invoke_migrate(
        _migrate_args(
            "agents", "foo", from_scope="project_shared", to_scope="user", apply_=False, yes=False
        )
    )
    assert preview.exit_code == 0, preview.output
    assert "will remove 2 stale runtime fan-out target(s)" in preview.output
    for path in seeded:
        assert str(path) in preview.output
        assert path.exists(), "dry-run must not delete anything"


def test_fanout_backup_failure_keeps_file_target(scope_layout, monkeypatch):
    """When the .bak snapshot of a diverged FILE target fails, the target
    must be KEPT — deleting without a backup is exactly the loss the
    guard exists to prevent."""
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "agents", "claude", "user", "foo")
    target.parent.mkdir(parents=True, exist_ok=True)
    diverged = _rendered_fanout_bytes(src, "agents", "claude") + b"\n# edit\n"
    target.write_bytes(diverged)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("memtomem.context.migrate.shutil.copy2", boom)

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output  # cleanup stays best-effort

    assert target.read_bytes() == diverged, "target deleted despite failed backup"
    assert not target.with_name(target.name + ".bak").exists()


def test_fanout_backup_failure_keeps_skill_dir(scope_layout, monkeypatch):
    """Skill-tree sibling of the file case (Codex design review): a failed
    ``copytree`` snapshot must keep the whole runtime skill dir — the
    heaviest id-6 loss path is the dir ``rmtree``."""
    _write_canonical_dir(scope_layout, "skills", "user", "foo", _SKILL_BODY_CLEAN)
    target = _runtime_fanout_path(scope_layout, "skills", "claude", "user", "foo")
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(_SKILL_BODY_CLEAN, encoding="utf-8")
    notes = "runtime-only bytes\n"
    (target / "notes.txt").write_text(notes, encoding="utf-8")

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("memtomem.context.migrate.shutil.copytree", boom)

    result = _invoke_migrate(
        _migrate_args("skills", "foo", from_scope="user", to_scope="project_local")
    )
    assert result.exit_code == 0, result.output

    assert (target / "notes.txt").read_text(encoding="utf-8") == notes, (
        "skill dir rmtree'd despite failed backup"
    )
    assert not (target.parent / ".bak" / "foo" / "notes.txt").exists()


# ── adopt_flat_to_dir (ADR-0022 rank 6) ──────────────────────────────────


def test_adopt_flat_to_dir_renames_byte_identical(tmp_path: Path) -> None:
    """A flat canonical is moved into ``<name>/agent.md`` with bytes intact and
    the flat file gone — the single conversion versioning needs."""
    flat = _write_flat(tmp_path, "agents", "foo", b"---\nx: 1\n---\nbody\n")
    dir_path = tmp_path / ".memtomem" / "agents" / "foo"

    new_working = adopt_flat_to_dir("agents", flat, dir_path)

    assert new_working == dir_path / "agent.md"
    assert new_working.read_bytes() == b"---\nx: 1\n---\nbody\n"
    assert not flat.exists()  # the flat sibling is consumed, not duplicated


def test_adopt_flat_to_dir_works_for_commands(tmp_path: Path) -> None:
    flat = _write_flat(tmp_path, "commands", "deploy", b"run\n")
    dir_path = tmp_path / ".memtomem" / "commands" / "deploy"
    new_working = adopt_flat_to_dir("commands", flat, dir_path)
    assert new_working == dir_path / "command.md"
    assert new_working.read_bytes() == b"run\n"
    assert not flat.exists()


def test_adopt_flat_to_dir_succeeds_without_lockfile_entry(tmp_path: Path) -> None:
    """The whole point of rank 6: a web-created flat file (no lockfile entry —
    which ``classify_migrate`` would mark ``skip_manual``) is still adoptable."""
    flat = _write_flat(tmp_path, "agents", "ui-made", b"body\n")
    # No ``_add_lock_entry`` call — classify_migrate would refuse this file.
    rows = classify_migrate(tmp_path, "agents", "ui-made")
    assert rows and rows[0].state == "skip_manual"  # confirms the dead-end

    new_working = adopt_flat_to_dir("agents", flat, tmp_path / ".memtomem" / "agents" / "ui-made")
    assert new_working.is_file()
    # The lockfile is never touched — adopt is provenance-agnostic.
    assert not (tmp_path / ".memtomem" / "lock.json").exists()


def test_adopt_flat_to_dir_missing_flat_raises(tmp_path: Path) -> None:
    (tmp_path / ".memtomem" / "agents").mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        adopt_flat_to_dir(
            "agents",
            tmp_path / ".memtomem" / "agents" / "ghost.md",
            tmp_path / ".memtomem" / "agents" / "ghost",
        )


def test_adopt_flat_to_dir_collision_refuses(tmp_path: Path) -> None:
    """flat + dir both present is the user-edit-bearing ``cleanup_flat`` case;
    adopt refuses it (FileExistsError) and leaves both files untouched."""
    flat = _write_flat(tmp_path, "agents", "foo", b"flat\n")
    _write_dir(tmp_path, "agents", "foo", b"dir\n")
    with pytest.raises(FileExistsError):
        adopt_flat_to_dir("agents", flat, tmp_path / ".memtomem" / "agents" / "foo")
    assert flat.read_bytes() == b"flat\n"  # untouched
    assert (tmp_path / ".memtomem" / "agents" / "foo" / "agent.md").read_bytes() == b"dir\n"


def test_adopt_flat_to_dir_unknown_type_raises(tmp_path: Path) -> None:
    flat = _write_flat(tmp_path, "agents", "foo", b"x\n")
    with pytest.raises(ValueError):
        adopt_flat_to_dir("skills", flat, tmp_path / ".memtomem" / "skills" / "foo")


def test_classify_lockfile_entry_unparseable_installed_at(tmp_path: Path) -> None:
    """A malformed installed_at STRING demotes to skip_manual, not a crash
    and not "clean" (#1247 id 1).

    Pre-fix the isinstance-only guard let the string through to
    ``_is_flat_file_dirty``'s unguarded ``fromisoformat`` → ValueError.
    Returning False there instead would be worse — False means clean,
    which would let migrate remove/overwrite a possibly-edited flat file
    on a corrupt entry."""
    import json

    _write_flat(tmp_path, "agents", "foo", b"v1\n")
    lock_path = tmp_path / ".memtomem" / "lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "version": 1,
                "agents": {"foo": {"wiki_commit": "0" * 40, "installed_at": "yesterday"}},
            }
        )
    )

    rows = classify_migrate(tmp_path)

    assert len(rows) == 1
    row = rows[0]
    assert row.state == "skip_manual"
    assert row.has_lock_entry is False
    assert row.flat_dirty is None


# ── #2313: the EXDEV copy reads a source only we can name ────────────


def _writer_racing_the_copy(monkeypatch, src_path: Path, body: str, *, when: str, layout: str):
    """Have an out-of-band writer recreate *src_path* around the EXDEV copy.

    The writer stands for anything that does not take our sidecar lock — an
    editor saving, a shell redirect, a ``git checkout`` restoring a file. It
    writes at the canonical path by NAME, which is the only way an out-of-band
    writer can find an artifact, and it is what the pre-#2313 cleanup then
    deleted.

    ``when="after"`` is the window the issue describes: the bytes are copied,
    the writer lands, the promote succeeds, and the cleanup removes whatever
    is sitting at the source path. ``when="before"`` is the control: it proves
    the copy is reading the parked entry rather than the canonical path, since
    a copy that read the path would carry the writer's bytes to the
    destination.

    Returns a dict the caller asserts on, so a cell cannot pass because the
    seam never fired.
    """
    import shutil as shutil_mod

    fired = {"count": 0}
    real_copytree = shutil_mod.copytree
    real_copy2 = shutil_mod.copy2

    def _write() -> None:
        # The shape is passed in rather than probed: by the time the writer
        # runs, the canonical path is EMPTY (that is the whole point), so
        # asking the path what it is would answer about nothing.
        fired["count"] += 1
        if layout == "dir":
            src_path.mkdir(parents=True, exist_ok=True)
            (src_path / _MANIFEST_NAME["agents"]).write_text(body, encoding="utf-8")
            return
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_text(body, encoding="utf-8")

    def _wrap(real):
        def wrapper(*args, **kwargs):
            if when == "before":
                _write()
                return real(*args, **kwargs)
            result = real(*args, **kwargs)
            _write()
            return result

        return wrapper

    monkeypatch.setattr(shutil_mod, "copytree", _wrap(real_copytree))
    monkeypatch.setattr(shutil_mod, "copy2", _wrap(real_copy2))
    return fired


_WRITER_BODY = "---\nname: foo\ndescription: written by the racer\n---\n\nracer bytes\n"


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize("layout", ["dir", "flat"])
def test_e4_exdev_writer_at_the_source_path_survives(scope_layout, monkeypatch, when, layout):
    """A writer that recreates the source path during the copy keeps its bytes.

    The defect this pins (#2313): the EXDEV fallback copied from the canonical
    source path and the caller then removed THAT PATH by name after the
    promote. A writer landing in the copy→promote window therefore lost
    everything it wrote, while the destination kept the older snapshot — the
    newer version existed nowhere.

    Mutation: restore the old ``shutil.rmtree(src_path)`` cleanup and every
    parametrization fails on the source-side assertion.
    """
    root = _canonical_root_for(scope_layout, "agents", "user")
    if layout == "dir":
        src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
    else:
        root.mkdir(parents=True, exist_ok=True)
        src = root / "foo.md"
        src.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")

    raised = _exdev_once(monkeypatch)
    fired = _writer_racing_the_copy(monkeypatch, src, _WRITER_BODY, when=when, layout=layout)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )

    assert result.exit_code == 0, result.output
    assert raised["once"], "the cell must have taken the EXDEV copy fallback"
    assert fired["count"] == 1, fired

    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    dst = dst_root / "foo" / "agent.md" if layout == "dir" else dst_root / "foo.md"
    # The move published the snapshot it actually copied — never the racer's
    # bytes, not even when the racer wrote before the copy ran, because the
    # copy reads the parked entry rather than the canonical path.
    assert dst.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    # ...and the racer's bytes are still where the racer put them.
    written = src / _MANIFEST_NAME["agents"] if layout == "dir" else src
    assert written.read_text(encoding="utf-8") == _WRITER_BODY

    # Neither store keeps a leftover: the holding entry is removed once the
    # destination is in place, and staging was promoted.
    assert not list(root.glob(".migrate-foo-*.tmp"))
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))


class TestTheHoldingClaimIsExclusiveAndUnwinds:
    """Unit cells for the source-side holding entry an EXDEV move parks in.

    The staging entry has had these since #2309; the holding entry is the same
    claim on the other side of the transfer, so it gets the same matrix. The
    shapes are not decoration: a claim written with a plain ``os.rename``
    replaces an EMPTY DIRECTORY silently and follows a DANGLING LINK, so a
    cell list without those two would stay green while the collider died.
    """

    @pytest.mark.parametrize(
        "collider",
        [
            "file",
            "empty_dir",
            "full_dir",
            pytest.param("dangling_link", marks=pytest.mark.requires_symlinks),
        ],
    )
    @pytest.mark.parametrize("shape", ["dir", "flat"])
    def test_an_occupied_holding_name_fails_closed(self, tmp_path, monkeypatch, collider, shape):
        from memtomem.context.migrate import TransferStagingBusyError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path) if shape == "dir" else _src_file(tmp_path)
        # One suffix for the staging attempt that reports EXDEV, then the
        # holding attempt and its retry — both land on the planted name.
        _force_staging_suffix(monkeypatch, _FORCED_HEX[2], _FORCED_HEX[0])
        _exdev_always(monkeypatch)
        planted = _plant(_forced_staging_path(src.parent, "reviewer", _FORCED_HEX[0]), collider)
        before = _collider_state(planted)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        # Nothing was removed to make room, the source never moved, and the
        # destination store was not touched at all.
        assert _collider_state(planted) == before
        body = (src / "agent.md") if shape == "dir" else src
        assert body.read_text(encoding="utf-8") == "source"
        assert list(dst_parent.iterdir()) == []

    @pytest.mark.parametrize("shape", ["dir", "flat"])
    def test_a_failed_copy_puts_the_source_back(self, tmp_path, monkeypatch, shape):
        """The stager owns its unwind: the caller never sees a moved source.

        ``transfer_artifact`` calls ``_stage_move`` OUTSIDE the try block its
        rollback ladder hangs off, which was safe only while a failed stage
        created nothing. The holding rename is a mutation, so a failure after
        it has to be undone here.

        Mutation: drop the ``except BaseException`` in ``_stage_move`` and the
        source stays parked under an internal name — every assertion below
        fails.
        """
        import shutil as shutil_mod

        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path) if shape == "dir" else _src_file(tmp_path)
        _exdev_always(monkeypatch)

        def boom(*args, **kwargs):
            # Witnessed HERE, mid-failure: the source is already parked, which
            # is what the unwind then has to put back. Asserting only the end
            # state would pass under a full revert, since the predecessor
            # never moved the source in the first place.
            assert not os.path.lexists(src), "the source must be parked before the copy"
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(shutil_mod, "copytree" if shape == "dir" else "copy2", boom)

        with pytest.raises(OSError) as exc_info:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        # The original failure surfaces — not a rollback error dressed up as
        # the cause.
        assert exc_info.value.errno == errno.EIO
        body = (src / "agent.md") if shape == "dir" else src
        assert body.read_text(encoding="utf-8") == "source"
        assert not list(src.parent.glob(".migrate-*"))
        assert list(dst_parent.iterdir()) == []

    def test_a_busy_destination_after_the_holding_rename_puts_the_source_back(
        self, tmp_path, monkeypatch
    ):
        """The same unwind, reached through the staging claim rather than the copy."""
        from memtomem.context.migrate import TransferStagingBusyError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        # Staging attempt (EXDEV), holding, then both copy-claim attempts on
        # the planted destination name.
        _force_staging_suffix(monkeypatch, _FORCED_HEX[2], _FORCED_HEX[3], _FORCED_HEX[0])
        _exdev_always(monkeypatch)
        planted = _plant(_forced_staging_path(dst_parent, "reviewer", _FORCED_HEX[0]), "full_dir")
        before = _collider_state(planted)

        with pytest.raises(TransferStagingBusyError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert (src / "agent.md").read_text(encoding="utf-8") == "source"
        assert not list(src.parent.glob(".migrate-*"))
        assert _collider_state(planted) == before

    def test_a_crashed_holding_entry_is_hidden_in_the_source_store(self, tmp_path, monkeypatch):
        """A leftover on the SOURCE side is as invisible as one on the other.

        The ADR now claims this about the source store, so it is pinned there
        rather than inferred from the destination-store cells: the predicate
        reads the name, and the name is the same on both sides.
        """
        from memtomem.context._names import internal_artifact_owner, is_internal_artifact_dir
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        _exdev_always(monkeypatch)

        claimed, holding = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )
        staging = claimed.path

        # Simulating the crash: the caller never gets to promote or clean up.
        assert holding is not None
        assert holding.path.parent == src.parent
        assert is_internal_artifact_dir(holding.path.name), holding.path.name
        assert internal_artifact_owner(holding.path.name) == "reviewer"
        assert (holding.path / "agent.md").read_text(encoding="utf-8") == "source"
        assert is_internal_artifact_dir(staging.name), staging.name


def _fail_promote(monkeypatch, src_path: Path, *, then=None):
    """Make the promote fail, optionally after running *then* first."""

    def boom(staging, dst):
        # Same witness as the copy-failure cells: at promote time the source
        # path is free, because the bytes were parked before the copy.
        assert not os.path.lexists(src_path), "the source must be parked before the promote"
        if then is not None:
            then()
        raise OSError(errno.EIO, "I/O error", str(dst))

    monkeypatch.setattr("memtomem.context.transfer._promote_move", boom)


@pytest.mark.parametrize("layout", ["dir", "flat"])
def test_e4_exdev_promote_failure_puts_the_source_back(scope_layout, monkeypatch, layout):
    """A failed promote on the EXDEV path restores the canonical source.

    The rollback ladder's "entry holding the source bytes" is the holding
    entry here, not staging, and it goes back to the canonical name with the
    no-replace rename.

    Mutation: leave the ladder restoring ``staging`` on this path and the
    source comes back as a byte COPY while the holding entry leaks — the
    residue assertions fail.
    """
    root = _canonical_root_for(scope_layout, "agents", "user")
    if layout == "dir":
        src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
        body = src / "agent.md"
    else:
        root.mkdir(parents=True, exist_ok=True)
        src = root / "foo.md"
        src.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")
        body = src
    before_ino = src.stat().st_ino

    raised = _exdev_once(monkeypatch)
    _fail_promote(monkeypatch, src)

    # ``catch_exceptions=False``, so an engine-level OSError surfaces here
    # rather than as an exit code — the rollback still ran on its way out.
    with pytest.raises(OSError):
        _invoke_migrate(
            _migrate_args(
                "agents",
                "foo",
                from_scope="user",
                to_scope="project_shared",
                confirm_project_shared=True,
            )
        )

    assert raised["once"]
    # Same bytes AND the same inode: renamed back, not rebuilt from the copy.
    assert body.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert src.stat().st_ino == before_ino
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    assert not (dst_root / "foo").exists() and not (dst_root / "foo.md").exists()
    assert not list(root.glob(".migrate-foo-*.tmp"))
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))


def test_e4_exdev_promote_failure_with_an_occupied_source_keeps_every_copy(
    scope_layout, monkeypatch, caplog
):
    """When the rename-back is refused, nothing is deleted to tidy up.

    Two writers' bytes are in play — the racer's at the canonical path and the
    user's in the holding entry — and the engine owns neither decision, so it
    keeps both and says so.

    "Says so" means BOTH preserved copies, counted. This is the EXDEV shape
    #2327 named: the holding entry and the destination-side copy both survive
    here on purpose, and a message that names one of them sends the operator
    to half the recovery.

    Mutation: drop staging unconditionally on the EXDEV path (the shape the
    design gate rejected) and the destination-side copy vanishes while the
    holding entry is the only thing left; assert on both and either mutation
    fails. Mutation: name the copies from the ladder's expectation instead of
    a probe and the count assertion below fails on the vanished-holding cell
    that follows.
    """
    import logging as _logging

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent

    def racer() -> None:
        src.mkdir(parents=True, exist_ok=True)
        (src / "agent.md").write_text(_WRITER_BODY, encoding="utf-8")

    raised = _exdev_once(monkeypatch)
    _fail_promote(monkeypatch, src, then=racer)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    # The racer keeps what it wrote.
    assert (src / "agent.md").read_text(encoding="utf-8") == _WRITER_BODY
    # The pre-move bytes survive in the holding entry, which is preserved.
    leftovers = list(root.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    assert (leftovers[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # ...and so does the destination-side copy. This is the assertion the
    # "drop staging unconditionally on EXDEV" mutation fails: without it, that
    # mutation leaves the same source-side state and the cell stays green.
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged
    assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # The racer lands before the rollback looks, so the ladder takes its
    # "src reappeared" arm, which reports what it looked at: src is occupied.
    # (The narrower race, an occupant appearing INSIDE the rename-back, is
    # pinned in the transfer suite through the rename primitive itself.)
    messages = [r.getMessage() for r in caplog.records]
    assert any("reappeared during apply" in m and str(src) in m for m in messages), messages
    # Both preserved copies are then named by a probe, with the cardinality
    # the probe found — not "the ONLY surviving copy" over a path that is one
    # of two.
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "2 surviving copies: " in survivor_lines[0], survivor_lines
    assert str(leftovers[0]) in survivor_lines[0], survivor_lines
    assert str(staged[0]) in survivor_lines[0], survivor_lines
    assert f"{staged[0]} is the entry this transfer created" in result.output, result.output
    assert f"{leftovers[0]} is the entry this transfer created" in result.output, result.output


def test_e4_exdev_a_failed_rename_back_names_both_surviving_copies(
    scope_layout, monkeypatch, caplog
):
    """A rename-back that fails leaves TWO copies here, and the log says two.

    The same-filesystem path really does end with one copy — staging IS the
    pre-move tree there — and the rename-back message was written for it:
    "the ONLY surviving copy of the source bytes". On the EXDEV path the
    destination-side copy survives as well, deliberately (#2313), so that
    sentence sent whoever was recovering by hand to one of the two places the
    bytes were (#2327).

    ``_restore_source`` sees one entry and now says only that it preserved it;
    the caller, which knows whether it is holding a second copy, counts.

    Mutation: put the cardinality claim back in ``_restore_source`` and the
    "no message claims uniqueness" assertion fails; drop the caller's survivor
    line and the count assertion fails with the destination-side copy named
    nowhere.
    """
    import logging as _logging

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent

    real_rename = _real_stage_rename()
    raised: dict[str, bool] = {"once": False}

    def fake_rename(a, b, **kwargs):
        if not raised["once"] and _crosses_stores(a, b):
            raised["once"] = True
            raise OSError(errno.EXDEV, "Cross-device link", str(a))
        if Path(b) == src:
            # The rollback's rename-back of the holding entry: refuse it the
            # way a read-only source store would.
            raise PermissionError(errno.EACCES, "Permission denied", str(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)
    _fail_promote(monkeypatch, src)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    assert not os.path.lexists(src), "the rename-back failed, so src stays empty"
    # Both copies are on disk: the parked source and the destination-side one.
    leftovers = list(root.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    assert (leftovers[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged
    assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    messages = [r.getMessage() for r in caplog.records]
    # The rename-back reports what it did to the entry it was handed, and
    # nothing about how many copies exist.
    assert any(
        "rename-back failed" in m
        and "the pre-move bytes are preserved at " + str(leftovers[0]) in m
        for m in messages
    ), messages
    assert not any("surviving copy of the source bytes" in m for m in messages), messages
    # The count comes from the caller, off a probe of both candidates.
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "2 surviving copies: " in survivor_lines[0], survivor_lines
    assert str(leftovers[0]) in survivor_lines[0], survivor_lines
    assert str(staged[0]) in survivor_lines[0], survivor_lines
    assert f"{staged[0]} is the entry this transfer created" in result.output, result.output
    assert f"{leftovers[0]} is the entry this transfer created" in result.output, result.output


def _exdev_then_break_the_rename_back(monkeypatch, src: Path, sabotage) -> dict[str, bool]:
    """EXDEV on the staging rename, then let *sabotage* run inside the rename-back.

    The rename-back is where two of ``_restore_source``'s four states are only
    reachable: the window between the ladder's probe of the holding entry and
    the syscall is exactly long enough for an out-of-band writer to occupy the
    source name, or to remove the entry we were about to put back. *sabotage*
    is that writer; the real primitive then reports whatever the sabotaged
    filesystem actually gives it, so the errno is the kernel's, not ours.
    """
    real_rename = _real_stage_rename()
    raised: dict[str, bool] = {"once": False}

    def fake_rename(a, b, **kwargs):
        if not raised["once"] and _crosses_stores(a, b):
            raised["once"] = True
            raise OSError(errno.EXDEV, "Cross-device link", str(a))
        if Path(b) == src:
            sabotage(Path(a))
        return real_rename(a, b, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", fake_rename)
    return raised


def test_e4_exdev_rename_back_refused_mid_flight_claims_no_uniqueness(
    scope_layout, monkeypatch, caplog
):
    """The refusal arm, on the path where two copies exist.

    The ladder only calls the rename-back when src looked FREE, so
    ``_restore_source``'s "src is occupied" arm is
    reached from here only through a racer that lands inside the syscall
    window. That arm carried the same "the ONLY surviving copy" claim as its
    sibling, and this is the shape where the claim is false: the EXDEV path
    keeps the destination-side copy on purpose (#2313).

    Mutation: restore the uniqueness wording to the refusal arm — the sibling
    cell above only exercises the failure arm and stays green — and the
    "no message claims uniqueness" assertion here fails.
    """
    import logging as _logging

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent

    def occupy(_entry: Path) -> None:
        # A writer outside our lock recreates the canonical name in the
        # window the ladder's probe left open; the real rename then refuses.
        src.mkdir(parents=True, exist_ok=True)
        (src / "agent.md").write_text(_WRITER_BODY, encoding="utf-8")

    raised = _exdev_then_break_the_rename_back(monkeypatch, src, occupy)
    _fail_promote(monkeypatch, src)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    # The racer keeps what it wrote; both of our copies are preserved.
    assert (src / "agent.md").read_text(encoding="utf-8") == _WRITER_BODY
    leftovers = list(root.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "rename-back refused" in m and "preserving the pre-move bytes at " + str(leftovers[0]) in m
        for m in messages
    ), messages
    assert not any("surviving copy of the source bytes" in m for m in messages), messages
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "2 surviving copies: " in survivor_lines[0], survivor_lines
    assert str(leftovers[0]) in survivor_lines[0], survivor_lines
    assert str(staged[0]) in survivor_lines[0], survivor_lines
    assert f"{staged[0]} is the entry this transfer created" in result.output, result.output
    assert f"{leftovers[0]} is the entry this transfer created" in result.output, result.output


def test_e4_exdev_rename_back_of_a_vanished_entry_says_it_is_gone(
    scope_layout, monkeypatch, caplog
):
    """The entry we were about to put back can go while we are putting it back.

    The ladder probes the holding entry, then hands it to the rename-back —
    and the message that comes out of a failure names it as preserved. That
    half was assumed rather than looked at, so a writer removing the entry
    inside that window produced a recovery path that did not exist (#2327).

    Mutation: drop the ``lexists(entry)`` probe and this cell reports the
    vanished holding entry as holding the bytes, while the survivor line
    (which does probe) names only the staged copy — the two lines contradict
    each other.
    """
    import logging as _logging
    import shutil as shutil_mod

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
    vanished: list[Path] = []

    def remove_it(entry: Path) -> None:
        vanished.append(entry)
        shutil_mod.rmtree(entry)

    raised = _exdev_then_break_the_rename_back(monkeypatch, src, remove_it)
    _fail_promote(monkeypatch, src)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    assert len(vanished) == 1, vanished
    assert not list(root.glob(".migrate-foo-*.tmp"))
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged
    assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "rename-back failed" in m and str(vanished[0]) + ", which held the" in m for m in messages
    ), messages
    assert not any("preserved at " + str(vanished[0]) in m for m in messages), messages
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "1 surviving copy: " + str(staged[0]) in survivor_lines[0], survivor_lines
    assert f"{staged[0]} is the entry this transfer created" in result.output, result.output
    assert f"{vanished[0]} is no longer there" in result.output, result.output


def test_e4_exdev_rename_back_loses_both_ends_at_once(scope_layout, monkeypatch, caplog):
    """The fourth quadrant: src taken AND the entry gone, in the same window.

    ``_restore_source``'s failure message makes two claims, and each is now
    probed, so there are four states — refused/failed x preserved/gone. Three
    of them are pinned by the cells above; without this one, collapsing
    "refused and the entry is gone too" back into the preserved wording passes
    the whole suite and puts a false recovery path back in front of an
    operator whose bytes are down to a single copy.

    One racer does both here because that is one actor's natural move: it
    takes the canonical name and clears the leftover it found beside it.

    Mutation: drop the ``preserved`` split from the refused arm and this cell
    reports the removed holding entry as preserved while the survivor line,
    which probes, names only the staged copy.
    """
    import logging as _logging
    import shutil as shutil_mod

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
    vanished: list[Path] = []

    def take_the_name_and_clear_the_leftover(entry: Path) -> None:
        vanished.append(entry)
        shutil_mod.rmtree(entry)
        src.mkdir(parents=True, exist_ok=True)
        (src / "agent.md").write_text(_WRITER_BODY, encoding="utf-8")

    raised = _exdev_then_break_the_rename_back(
        monkeypatch, src, take_the_name_and_clear_the_leftover
    )
    _fail_promote(monkeypatch, src)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    assert len(vanished) == 1, vanished
    # The racer keeps the canonical name; the source side holds nothing of ours.
    assert (src / "agent.md").read_text(encoding="utf-8") == _WRITER_BODY
    assert not list(root.glob(".migrate-foo-*.tmp"))
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged
    assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "rename-back refused" in m and str(vanished[0]) + ", which held the" in m for m in messages
    ), messages
    assert not any("preserving the pre-move bytes at " + str(vanished[0]) in m for m in messages), (
        messages
    )
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "1 surviving copy: " + str(staged[0]) in survivor_lines[0], survivor_lines
    assert f"{staged[0]} is the entry this transfer created" in result.output, result.output
    assert f"{vanished[0]} is no longer there" in result.output, result.output


def test_e4_rollback_with_nothing_left_offers_no_recovery_path(scope_layout, monkeypatch, caplog):
    """When no copy survives, the log says that — it does not name one.

    The same-filesystem end of the ladder: the rename that consumed src IS
    what produced staging, so if something removes staging while the promote
    is failing, the artifact is gone from every name the engine knows. The
    honest message is that there is nothing to recover; naming the staging
    path "as a recovery copy" would send the operator after bytes that are
    not there, which is the whole of #2327.

    Mutation: write the survivor line from the candidates instead of a probe
    and this cell reports two paths that do not exist.
    """
    import logging as _logging
    import shutil as shutil_mod

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")

    def vanish() -> None:
        for staged in dst_root.glob(".migrate-foo-*.tmp"):
            shutil_mod.rmtree(staged)

    _fail_promote(monkeypatch, src, then=vanish)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    # The premise of the cell: nothing is left on either side.
    assert not os.path.lexists(src)
    assert not list(root.glob(".migrate-foo-*.tmp"))
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))
    assert not (dst_root / "foo").exists()

    messages = [r.getMessage() for r in caplog.records]
    survivor_lines = [m for m in messages if "surviving" in m or "no transfer staging copy" in m]
    assert len(survivor_lines) == 1, messages
    # An observation about the paths checked, not a verdict that nothing is
    # left (#3608): the canonical path is named as unchecked.
    assert (
        "the pre-move bytes of " + str(src) + " were not restored by this "
        "transfer, and no transfer staging copy of them was found" in survivor_lines[0]
    ), survivor_lines
    assert ".migrate-foo-" not in survivor_lines[0], survivor_lines
    assert "is no longer there" in result.output, result.output
    assert "is the entry this transfer created" not in result.output, result.output


@pytest.mark.parametrize("layout", ["dir", "flat"])
def test_e4_exdev_holding_removal_failure_is_reported_per_shape(scope_layout, monkeypatch, layout):
    """Both removal branches report a partial move, not a silent success.

    A flat canonical is unlinked and a dir tree is ``rmtree``-d, so a cell
    list covering only the tree branch would let an ``unlink`` failure be
    swallowed while the pre-move bytes sat on disk under a name nothing lists.
    """
    import shutil as shutil_mod

    root = _canonical_root_for(scope_layout, "agents", "user")
    if layout == "dir":
        _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
    else:
        root.mkdir(parents=True, exist_ok=True)
        (root / "foo.md").write_text(_AGENT_BODY_CLEAN, encoding="utf-8")

    _exdev_once(monkeypatch)

    def _is_holding(path) -> bool:
        target = Path(path)
        return target.parent == root and target.name.startswith(".migrate-foo-")

    real_rmtree = shutil_mod.rmtree
    real_unlink = Path.unlink

    def fake_rmtree(path, *args, **kwargs):
        if _is_holding(path):
            raise PermissionError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    def fake_unlink(self, *args, **kwargs):
        if _is_holding(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr("memtomem.context.transfer.shutil.rmtree", fake_rmtree)
    monkeypatch.setattr(Path, "unlink", fake_unlink)

    # The CLI translates the engine's MigratePartialError into its own
    # one-line error, so the assertion is on what the operator reads.
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )

    assert result.exit_code != 0, result.output
    assert "failed to remove stale source" in result.output
    assert "Both canonicals" not in result.output
    leftovers = list(root.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    dst = dst_root / "foo" / "agent.md" if layout == "dir" else dst_root / "foo.md"
    assert dst.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN


def test_copy_mode_still_refuses_a_junction_shaped_source(tmp_path, monkeypatch):
    """The copy-mode junction guard needs a witness of its own.

    ``_stage_move`` asks the junction question early now, about the source,
    so the move-path cell no longer reaches the guard inside
    ``_stage_copy_into`` — and ``transfer._stage_copy`` calls that stager
    directly, with no early question in front of it. Without this cell,
    deleting the guard there is invisible: a junction would reach ``copytree``,
    which recurses INTO one, materializing out-of-tree bytes into a possibly
    git-tracked destination tier.
    """
    from memtomem.context.migrate import _stage_copy_into

    dst_parent = tmp_path / "dest"
    dst_parent.mkdir()
    src = _src_tree(tmp_path)
    real_is_junction = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda self: self == src or real_is_junction(self))

    with pytest.raises(OSError) as exc_info:
        _stage_copy_into(src, dst_parent, name_hint="reviewer")

    assert exc_info.value.errno == errno.EINVAL
    assert list(dst_parent.iterdir()) == []


def test_a_refused_junction_source_is_never_moved(tmp_path, monkeypatch):
    """Asking early is not only about which path gets probed.

    The refusal happens before the holding rename, so a source the engine
    will not copy is never taken off its own name. Move the question after
    the claim and this cell fails: the artifact ends up parked under an
    internal name by an operation that then refused to do anything.
    """
    from memtomem.context.migrate import _stage_move

    dst_parent = tmp_path / "dest"
    dst_parent.mkdir()
    src = _src_tree(tmp_path)
    _exdev_always(monkeypatch)
    real_is_junction = Path.is_junction
    monkeypatch.setattr(Path, "is_junction", lambda self: self == src or real_is_junction(self))

    with pytest.raises(OSError) as exc_info:
        _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

    assert exc_info.value.errno == errno.EINVAL
    assert (src / "agent.md").read_text(encoding="utf-8") == "source"
    assert not list(src.parent.glob(".migrate-*"))
    assert list(dst_parent.iterdir()) == []


def test_e4_exdev_a_vanished_holding_entry_names_the_staged_copy(scope_layout, monkeypatch, caplog):
    """When the parked source disappears, the rollback says what is left.

    The design gate's counter-example: something removes the holding entry
    during the copy, then the promote fails. Staging is now the only copy of
    the pre-move bytes, so it must be kept — and, just as importantly, named.
    A recovery copy nobody can name is a copy nobody recovers.

    It must also NOT be named alongside the entry that vanished: the rollback
    ladder's idea of where the pre-move bytes are was formed before the copy,
    and pointing a hand recovery at a path that is no longer there is the
    failure #2327 fixed. So the survivor line here is measured — one copy,
    the one on disk.

    Mutation: drop the destination-side copy on this path (the shape the gate
    rejected) and the surviving-copy assertion fails; delete the ERROR arm and
    the log assertion fails while the bytes sit somewhere nothing mentions;
    name the survivors from ``restore_from``/``staging`` without probing and
    the vanished holding entry reappears in the count.
    """
    import logging as _logging
    import shutil as shutil_mod

    root = _canonical_root_for(scope_layout, "agents", "user")
    src = _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN).parent
    vanished: list[Path] = []

    def vanish() -> None:
        for leftover in root.glob(".migrate-foo-*.tmp"):
            vanished.append(leftover)
            shutil_mod.rmtree(leftover)

    raised = _exdev_once(monkeypatch)
    _fail_promote(monkeypatch, src, then=vanish)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    # Not restored, so the move is reported partial rather than as the
    # failure that sent it to the rollback (#3619).
    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )
    assert result.exit_code != 0, result.output
    assert "could not confirm that the source was restored" in result.output, result.output

    assert raised["once"]
    assert not list(root.glob(".migrate-foo-*.tmp"))
    dst_root = _canonical_root_for(scope_layout, "agents", "project_shared")
    staged = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(staged) == 1, staged
    assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    messages = [r.getMessage() for r in caplog.records]
    survivor_lines = [m for m in messages if "surviving" in m]
    assert len(survivor_lines) == 1, messages
    assert "1 surviving copy: " + str(staged[0]) in survivor_lines[0], survivor_lines
    # NEGATIVE: the entry that went away is not offered as somewhere to
    # recover from. It is still named — as gone — by the "cannot be put back"
    # line, which is a different claim.
    assert len(vanished) == 1, vanished
    assert str(vanished[0]) not in survivor_lines[0], survivor_lines
    # ...and the check that DID look at it says so, naming it as gone. Since
    # #3619 that is ``_restore_source``'s own check, the one whose answer the
    # raised error is worded from; drop its absent arm and the operator is
    # never told why no rename was attempted.
    assert any("cannot be put back" in m and str(vanished[0]) in m for m in messages), messages
    # On this path the destination staging copy survives, so no line may say
    # nothing is left to put back.
    assert not any("nothing left" in m for m in messages), messages
    assert f"{vanished[0]} is no longer there" in result.output, result.output
    assert "is the entry this transfer created" in result.output, result.output


def _vanish_holding_before_our_removal(monkeypatch, root: Path, layout: str) -> None:
    """Make the holding entry disappear just before the move removes it.

    The race the ``ENOENT`` acceptance exists for: something else removes the
    parked source between our shape test and our removal call, so the call
    lands on a name that is already absent. The two shapes take DIFFERENT
    removal branches — a directory tree goes to ``rmtree``, a flat artifact to
    ``unlink`` — and a fake that only knows one of them leaves the other
    branch's ``ENOENT`` acceptance unexercised.
    """
    import shutil as shutil_mod

    def is_holding(path: Path) -> bool:
        return path.parent == root and path.name.startswith(".migrate-foo-")

    if layout == "dir":
        real_rmtree = shutil_mod.rmtree

        def vanishing_rmtree(path, *args, **kwargs):
            target = Path(path)
            if is_holding(target):
                # Someone else got there first. The second call is OURS, and
                # it fails with ENOENT over a name that is already absent.
                real_rmtree(path, *args, **kwargs)
            return real_rmtree(path, *args, **kwargs)

        monkeypatch.setattr("memtomem.context.transfer.shutil.rmtree", vanishing_rmtree)
        return

    real_unlink = Path.unlink

    def vanishing_unlink(self, *args, **kwargs):
        if is_holding(self):
            real_unlink(self, *args, **kwargs)
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", vanishing_unlink)


@pytest.mark.parametrize("layout", ["dir", "flat"])
def test_e4_exdev_a_holding_entry_removed_by_someone_else_is_not_a_partial_move(
    scope_layout, monkeypatch, layout
):
    """A removal that already happened is a removal, not a failure.

    If the holding entry is gone by the time the move cleans up, the goal —
    that name is absent — already holds. Reporting a partial move there would
    announce a source-side copy that does not exist AND skip the bookkeeping
    and fan-out cleanup a completed move owes.

    Both shapes, because the acceptance sits under two different calls:
    ``rmtree`` for a directory artifact, ``unlink`` for a flat one and for a
    parked symlink. The flat branch went unexercised when this cell covered
    only the tree (#2327).

    Mutation: let the ``ENOENT`` propagate and the move reports a partial
    failure over a destination that is perfectly complete.
    """
    root = _canonical_root_for(scope_layout, "agents", "user")
    if layout == "dir":
        _write_canonical_dir(scope_layout, "agents", "user", "foo", _AGENT_BODY_CLEAN)
        landed = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo" / "agent.md"
    else:
        root.mkdir(parents=True, exist_ok=True)
        (root / "foo.md").write_text(_AGENT_BODY_CLEAN, encoding="utf-8")
        landed = _canonical_root_for(scope_layout, "agents", "project_shared") / "foo.md"
    raised = _exdev_once(monkeypatch)
    _vanish_holding_before_our_removal(monkeypatch, root, layout)

    result = _invoke_migrate(
        _migrate_args(
            "agents",
            "foo",
            from_scope="user",
            to_scope="project_shared",
            confirm_project_shared=True,
        )
    )

    assert result.exit_code == 0, result.output
    assert raised["once"]
    assert "failed to remove stale source" not in result.output
    assert landed.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not list(root.glob(".migrate-foo-*.tmp"))


def test_e4_exdev_a_vanished_holding_entry_still_pays_what_the_move_owes(scope_layout, monkeypatch):
    """Accepting the absent entry is only right if the move then FINISHES.

    The reason a removal that already happened is not a failure is that the
    two steps after it — dropping the source project's ``lock.json`` entry and
    clearing the source-scope runtime fan-out — are what a completed move
    owes, and a partial-move error would skip both. The predecessor cell
    asserted neither, so the acceptance could have been paired with a silent
    early exit and stayed green (#2327).

    Mutation: return early after the holding removal (or skip the lockfile /
    fan-out step) and the dangling entry or the stale fan-out file survives —
    exactly the ``mm context status`` noise the bookkeeping exists to prevent.
    """
    project = scope_layout["project_root"]
    root = _canonical_root_for(scope_layout, "agents", "project_shared")
    _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN)
    _add_lock_entry(project, "agents", "foo")
    seeded = _seed_runtime_fanout(
        scope_layout, "agents", "project_shared", "foo", _AGENT_BODY_CLEAN
    )
    # Not vacuous: both obligations have something to do before the move.
    assert Lockfile.at(project).read_entry("agents", "foo") is not None
    assert all(path.exists() for path in seeded), seeded

    raised = _exdev_once(monkeypatch)
    _vanish_holding_before_our_removal(monkeypatch, root, "dir")

    result = _invoke_migrate(
        _migrate_args("agents", "foo", from_scope="project_shared", to_scope="user")
    )

    assert result.exit_code == 0, result.output
    assert raised["once"]
    dst = _canonical_root_for(scope_layout, "agents", "user") / "foo" / "agent.md"
    assert dst.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not list(root.glob(".migrate-foo-*.tmp"))
    # Obligation 1: the source project no longer tracks an artifact that has
    # left project_shared.
    assert Lockfile.at(project).read_entry("agents", "foo") is None
    # Obligation 2: the source-scope fan-out is gone.
    for path in seeded:
        assert not path.exists(), f"expected stale fan-out cleaned: {path}"


@pytest.mark.parametrize("shape", ["dir", "flat"])
def test_a_failed_copy_keeps_the_partial_when_the_holding_entry_is_gone(
    tmp_path, monkeypatch, caplog, shape
):
    """A half-filled staging entry is not swept when it is all that is left.

    The fill's cleanup rests on "the source is still there to rebuild from".
    Copy mode owns that claim; an EXDEV move does not, because the source it
    reads IS the holding entry and the canonical path is already empty. If
    that entry disappears while the fill is failing, deleting the partial copy
    would complete a loss the failure only started — and the rollback then has
    nothing to put back, so the bytes exist nowhere.

    Mutation: drop the ``src_is_recoverable`` argument (or let the cleanup run
    unconditionally) and the surviving-copy assertion fails with the bytes
    gone from disk entirely.
    """
    import logging as _logging
    import shutil as shutil_mod

    from memtomem.context.migrate import MigratePartialError, _stage_move

    dst_parent = tmp_path / "dest"
    dst_parent.mkdir()
    src = _src_tree(tmp_path) if shape == "dir" else _src_file(tmp_path)
    _exdev_always(monkeypatch)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")

    vanished: list[Path] = []

    def fill_then_vanish(source, target, *args, **kwargs):
        # A partial fill lands, then an outside actor removes the holding
        # entry we were reading, and only then does the copy fail.
        vanished.append(Path(source))
        if shape == "dir":
            Path(target).mkdir(parents=True, exist_ok=True)
            (Path(target) / "agent.md").write_text("source", encoding="utf-8")
            shutil_mod.rmtree(source)
        else:
            Path(target).write_text("source", encoding="utf-8")
            Path(source).unlink()
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(shutil_mod, "copytree" if shape == "dir" else "copy2", fill_then_vanish)

    # Not restored, so the stage reports a partial move whose cause is the
    # fill's own error (#3619), naming the partial copy it kept.
    with pytest.raises(MigratePartialError) as exc_info:
        _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

    cause = exc_info.value.__cause__
    assert isinstance(cause, OSError) and cause.errno == errno.EIO, cause
    # Nothing survives on the source side — that is the premise of the cell.
    assert not os.path.lexists(src)
    assert not list(src.parent.glob(".migrate-*"))
    # ...so the partial copy is kept, and named.
    survivors = list(dst_parent.glob(".migrate-reviewer-*"))
    assert len(survivors) == 1, survivors
    body = survivors[0] / "agent.md" if shape == "dir" else survivors[0]
    assert body.read_text(encoding="utf-8") == "source"
    assert f"{survivors[0]} is the entry this transfer created" in str(exc_info.value)
    messages = [r.getMessage() for r in caplog.records]
    assert any("not removing the partial copy at " + str(survivors[0]) in m for m in messages), (
        messages
    )
    # Kept as a place to inspect, not as the last thing holding the bytes:
    # the holding entry's absence from its name does not show it is gone.
    assert not any("only thing left" in m for m in messages), messages
    # ``_stage_move`` unwinds itself here, so its rename-back is the LAST word
    # — no caller survivor line follows it (#2327). It must therefore not
    # report the holding entry it could not put back as holding anything: that
    # entry is what just went away.
    assert len(vanished) == 1, vanished
    assert not any("preserved at " + str(vanished[0]) in m for m in messages), messages
    # The absence is seen before any rename is attempted (#3608): a rename-back
    # runs only on an entry shown to be ours, so an absent one is reported as
    # gone without one.
    assert any(
        str(vanished[0]) + ", which held the pre-move bytes, is gone" in m for m in messages
    ), messages


@pytest.mark.parametrize("discard", ["succeeds", "fails"])
@pytest.mark.parametrize("shape", ["dir", "flat"])
def test_a_failed_fill_whose_rename_back_fails_is_a_partial_move(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str, discard: str
) -> None:
    """#3619: the stage's own unwind reports a partial move, naming every entry it made.

    EXDEV path: the fill fails with the holding entry still ours, so the
    partial copy is discarded best-effort — and that discard can itself fail
    and leave the copy behind. Then the rename-back fails. The fill's error
    would read as retryable while the source is parked, so the unwind raises a
    partial move instead, worded from one check of the holding entry and one of
    the partial copy, whatever the discard did to it.
    """
    import shutil as shutil_mod

    from memtomem.context import migrate as migrate_mod
    from memtomem.context.migrate import MigratePartialError, _stage_move

    dst_parent = tmp_path / "dest"
    dst_parent.mkdir()
    src = _src_tree(tmp_path) if shape == "dir" else _src_file(tmp_path)
    dst_path = dst_parent / src.name
    _exdev_always(monkeypatch)
    exdev_rename = migrate_mod.rename_no_replace

    def rename(a, b, **kwargs):
        if Path(b) == src:
            raise OSError(errno.EIO, "injected rename-back failure", str(a))
        return exdev_rename(a, b, **kwargs)

    def fill_fails(source, target, *args, **kwargs):
        if shape == "dir":
            Path(target).mkdir(parents=True, exist_ok=True)
            (Path(target) / "agent.md").write_text("partial", encoding="utf-8")
        else:
            Path(target).write_text("partial", encoding="utf-8")
        raise OSError(errno.EIO, "injected fill failure")

    monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
    monkeypatch.setattr(shutil_mod, "copytree" if shape == "dir" else "copy2", fill_fails)
    if discard == "fails":
        monkeypatch.setattr(migrate_mod, "_remove_staging_entry", lambda path: None)

    with pytest.raises(MigratePartialError) as exc_info:
        _stage_move(src, dst_path, name_hint="reviewer", label="agents/reviewer")

    message = str(exc_info.value)
    assert exc_info.value.src_path == src
    assert exc_info.value.dst_path == dst_path
    assert message.startswith("transfer of agents/reviewer did not complete")
    assert "injected fill failure" in str(exc_info.value.__cause__)
    parked = list(src.parent.glob(".migrate-reviewer-*"))
    assert len(parked) == 1, parked
    assert f"{parked[0]} is the entry this transfer created" in message
    partial = list(dst_parent.glob(".migrate-reviewer-*"))
    if discard == "succeeds":
        assert partial == []
        assert "is no longer there" in message
    else:
        assert len(partial) == 1, partial
        assert f"{partial[0]} is the entry this transfer created" in message
        assert "it may be incomplete or empty" in message


def test_a_claim_renders_as_its_path_not_as_a_dataclass():
    """A claim in a message must read as the path, on every platform.

    Rollback ERRORs are the whole of what a hand recovery has to go on, and
    ``logger`` takes its arguments as ``object`` — so a claim passed to a
    ``%s`` is a mistake no type checker sees. The default repr would render
    ``StagingClaim(path=WindowsPath('C:/…'))``: on POSIX that still contains
    ``str(path)`` as a substring, so a caller matching on the path finds it
    and the damage stays invisible; on Windows the repr spells separators the
    other way and the match fails. This pins the rendering rather than the
    absence of the mistake, because the mistake is the kind that comes back.
    """
    from memtomem.context.migrate import StagingClaim

    claim = StagingClaim(path=Path("dest") / ".migrate-foo-1-aaaaaaaa.tmp", identity=(1, 2))

    assert str(claim) == str(claim.path)
    assert f"preserved at {claim}" == f"preserved at {claim.path}"
    assert "StagingClaim" not in f"{claim}"


class TestTheHoldingEntryIsCarriedAsAnObject:
    """#2314 on the #2313 holding entry: a parked source is claimed too.

    The EXDEV path renames the canonical source into a holding entry beside
    itself and copies THAT into staging. Every later step — the copy that
    reads it, the cleanup that decides whether the partial fill may go, the
    rename-back, the post-promote removal — used to address it by pathname.
    An entry replaced in any of those windows is somebody else's object, and
    the artifact we parked is under a name we no longer know.
    """

    @staticmethod
    def _usurp(path: Path) -> Path:
        """Rename the parked entry aside and leave a foreign one behind."""
        aside = path.with_name(path.name + ".aside")
        path.rename(aside)
        if aside.is_dir() and not aside.is_symlink():
            path.mkdir()
            path.chmod(0o700)
            (path / "theirs.md").write_text("theirs", encoding="utf-8")
        else:
            path.write_text("theirs", encoding="utf-8")
        return aside

    def test_the_copy_refuses_to_read_a_replaced_holding_entry(self, tmp_path, monkeypatch):
        """A read is a way to launder a stranger's bytes into a canonical name.

        The copy feeds staging, staging is promoted: copying whatever answers
        to the holding pathname would publish an artifact this transfer never
        parked, and Gate A would have scanned it under our name.
        """
        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import (
            MigratePartialError,
            StagingIdentityLostError,
            _stage_move,
        )

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        _exdev_always(monkeypatch)
        aside: list[Path] = []
        real_claim = migrate_mod._claim_transfer_staging

        def claim_then_usurp(parent, name_hint, claim):
            # The replacement lands the instant after the source is parked and
            # BEFORE the copy reads it — the window a check inside the copy's
            # own callee would already be too late for.
            claimed = real_claim(parent, name_hint, claim)
            if parent == src.parent and not aside:
                aside.append(self._usurp(claimed.path))
            return claimed

        monkeypatch.setattr(migrate_mod, "_claim_transfer_staging", claim_then_usurp)

        # The read is refused, and the unwind then reports the state that
        # refusal leaves behind: the canonical name is empty and the parked
        # entry is not ours, so the artifact is unaccounted for. The refusal
        # itself is the cause, which is what names the guard that fired.
        with pytest.raises(MigratePartialError) as exc_info:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        cause = exc_info.value.__cause__ or exc_info.value.__context__
        assert isinstance(cause, StagingIdentityLostError), cause
        assert "Refused: copy the parked source into staging" in str(cause)
        # Their entry is untouched, ours is still on disk under the aside name,
        # and nothing was staged at the destination from either.
        planted = [p for p in src.parent.glob(".migrate-*") if not p.name.endswith(".aside")]
        assert len(planted) == 1 and (planted[0] / "theirs.md").exists()
        assert (aside[0] / "agent.md").read_text(encoding="utf-8") == "source"

    def test_a_replaced_holding_entry_does_not_authorize_dropping_the_partial(
        self, tmp_path, monkeypatch, caplog
    ):
        """Presence is not ownership, and the partial copy is what is left.

        The cleanup asks "are these bytes recoverable from the source?". A
        replacement satisfies a presence check as convincingly as our own
        entry did, and answering yes deletes the only partial copy of the
        artifact we parked.
        """
        import logging as _logging
        import shutil as shutil_mod

        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        _exdev_always(monkeypatch)
        caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")
        done: list[bool] = []

        def fill_then_usurp(source, target, *args, **kwargs):
            # A partial fill lands; the parked entry is then REPLACED (not
            # removed) and only afterwards does the copy fail.
            Path(target).mkdir(parents=True, exist_ok=True)
            (Path(target) / "agent.md").write_text("source", encoding="utf-8")
            if not done:
                self._usurp(Path(source))
                done.append(True)
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(shutil_mod, "copytree", fill_then_usurp)

        with pytest.raises(Exception):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        survivors = list(dst_parent.glob(".migrate-reviewer-*"))
        assert len(survivors) == 1, survivors
        assert (survivors[0] / "agent.md").read_text(encoding="utf-8") == "source"
        assert any("not removing the partial copy" in r.getMessage() for r in caplog.records)

    def test_a_replaced_holding_entry_is_not_renamed_back_onto_the_source(
        self, tmp_path, monkeypatch
    ):
        """The unwind's rename-back is a consumer, and reports the real state.

        The canonical name is empty and the entry we parked is gone from the
        name we parked it under, so the artifact is unaccounted for. Reporting
        the fill's own error would send the operator to retry a move whose
        source is no longer where they left it.
        """
        import shutil as shutil_mod

        from memtomem.context.migrate import MigratePartialError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        _exdev_always(monkeypatch)
        done: list[bool] = []

        def fail_after_usurp(source, target, *args, **kwargs):
            # The replacement lands after the copy has read what it needed, so
            # the failure below sends us into the unwind with a foreign entry
            # sitting on the parked name.
            Path(target).mkdir(parents=True, exist_ok=True)
            if not done:
                self._usurp(Path(source))
                done.append(True)
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(shutil_mod, "copytree", fail_after_usurp)

        with pytest.raises(MigratePartialError) as exc_info:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert "Do NOT retry" in exc_info.value.message
        assert not os.path.lexists(src), "the canonical name stays empty"
        planted = [p for p in src.parent.glob(".migrate-*") if not p.name.endswith(".aside")]
        assert len(planted) == 1 and (planted[0] / "theirs.md").exists()


@pytest.mark.parametrize("shape", ["dir", "flat"])
def test_copy_mode_still_sweeps_its_own_partial_fill(tmp_path, monkeypatch, shape):
    """The preservation rule must not leak into copy mode.

    Copy mode reads the canonical artifact and never consumes it, so a
    half-filled staging entry there is always rebuildable and always goes —
    otherwise every ordinary copy failure would leak a tree nothing reaps.

    Mutation: preserve unconditionally and this cell fails with a leftover in
    the destination store.
    """
    import shutil as shutil_mod

    from memtomem.context.migrate import _stage_copy_into

    dst_parent = tmp_path / "dest"
    dst_parent.mkdir()
    src = _src_tree(tmp_path) if shape == "dir" else _src_file(tmp_path)

    def boom(*args, **kwargs):
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(shutil_mod, "copytree" if shape == "dir" else "copy2", boom)

    with pytest.raises(OSError):
        _stage_copy_into(src, dst_parent, name_hint="reviewer")

    assert list(dst_parent.iterdir()) == []
    body = (src / "agent.md") if shape == "dir" else src
    assert body.read_text(encoding="utf-8") == "source"


def _zero_inodes(monkeypatch, *, only=None) -> None:
    """Make ``Path.lstat`` answer ``st_ino == 0``, as an identity-less FS does.

    *only*, when given, limits it to the paths it accepts; otherwise every
    entry reports zero, which is the filesystem #3545 describes.
    """
    real_lstat = Path.lstat

    class _Zeroed:
        def __init__(self, info):
            self._info = info

        def __getattr__(self, name):
            return getattr(self._info, name)

        st_ino = 0

    def lstat(self, *args, **kwargs):
        info = real_lstat(self, *args, **kwargs)
        return _Zeroed(info) if only is None or only(self) else info

    monkeypatch.setattr(Path, "lstat", lstat)


class TestAMoveAsksForTheSourceIdentityFirst:
    """#3545: a move refuses before it consumes a source it could not vouch for.

    On both move paths the entry a rollback would have to verify is the
    source's own inode after a rename — staging on one filesystem, the holding
    entry across two. If the source has no readable identity, neither will
    that entry, and a refusal discovered after the rename is a partial commit.
    So the question is asked of the source, before either rename.
    """

    @staticmethod
    def _spy_renames(monkeypatch) -> list[tuple[Path, Path]]:
        import memtomem.context.migrate as migrate_mod

        calls: list[tuple[Path, Path]] = []
        real = migrate_mod.rename_no_replace

        def spy(src, dst, **kwargs):
            calls.append((Path(src), Path(dst)))
            return real(src, dst, **kwargs)

        monkeypatch.setattr(migrate_mod, "rename_no_replace", spy)
        return calls

    def test_a_source_without_file_identity_is_refused_unmoved(self, tmp_path, monkeypatch):
        from memtomem.context.migrate import StagingIdentityLostError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        renames = self._spy_renames(monkeypatch)
        _zero_inodes(monkeypatch)

        with pytest.raises(StagingIdentityLostError, match="does not report file identity"):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert renames == [], "the source was renamed before the refusal"
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"
        assert list(dst_parent.iterdir()) == []
        assert sorted(p.name for p in src.parent.iterdir()) == ["reviewer"]

    def test_an_unreadable_source_identity_is_refused_unmoved(self, tmp_path, monkeypatch):
        """``os.path.lexists`` would answer False here and wave the move through."""
        from memtomem.context.migrate import StagingIdentityLostError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        renames = self._spy_renames(monkeypatch)
        real_lstat = Path.lstat
        probes: list[Path] = []

        def lstat(self, *args, **kwargs):
            if self == src:
                probes.append(self)
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return real_lstat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)

        with pytest.raises(StagingIdentityLostError, match="could not be read"):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert len(probes) == 1, "the source is probed once, not re-read"
        assert renames == []
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"
        assert list(dst_parent.iterdir()) == []

    def test_any_other_probe_failure_propagates_before_any_rename(self, tmp_path, monkeypatch):
        """Only a permission error is translated; the rest is raised as it came."""
        from memtomem.context.migrate import StagingIdentityLostError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        renames = self._spy_renames(monkeypatch)
        real_lstat = Path.lstat
        boom = OSError(errno.EIO, "I/O error", "probe")

        def lstat(self, *args, **kwargs):
            if self == src:
                raise boom
            return real_lstat(self, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)

        with pytest.raises(OSError) as exc_info:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert exc_info.value is boom
        assert not isinstance(exc_info.value, StagingIdentityLostError)
        assert renames == []
        assert (src / "agent.md").read_text(encoding="utf-8") == "source"

    def test_a_missing_source_is_left_to_the_rename(self, tmp_path, monkeypatch):
        """Absence is the rename's to report, in its own vocabulary, as before.

        The spy is what makes this about the rename: a preflight that let its
        own ``FileNotFoundError`` escape would raise the same type without one.
        """
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = tmp_path / "src" / "reviewer"
        src.parent.mkdir()
        renames = self._spy_renames(monkeypatch)

        with pytest.raises(FileNotFoundError):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert [r[0] for r in renames] == [src], renames

    @pytest.mark.requires_symlinks
    def test_a_dangling_link_source_is_judged_by_its_own_inode(self, tmp_path):
        """The rename moves the link, so the link is what has to have an identity."""
        from memtomem.context.migrate import _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = tmp_path / "src" / "reviewer.md"
        src.parent.mkdir()
        src.symlink_to(tmp_path / "no-such-target")

        staged = _stage_move(
            src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer"
        )

        assert staged.holding is None
        assert staged.staging.path.is_symlink()
        assert not os.path.lexists(src)

    @pytest.mark.requires_symlinks
    def test_a_dangling_link_without_its_own_identity_is_refused(self, tmp_path, monkeypatch):
        """The probe reads the link, not its target.

        Only the link reports a zero inode. A ``stat`` would follow it to the
        missing target and defer to the rename, which would then move it.
        """
        from memtomem.context.migrate import StagingIdentityLostError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = tmp_path / "src" / "reviewer.md"
        src.parent.mkdir()
        src.symlink_to(tmp_path / "no-such-target")
        renames = self._spy_renames(monkeypatch)
        _zero_inodes(monkeypatch, only=lambda p: p == src)

        with pytest.raises(StagingIdentityLostError, match="does not report file identity"):
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        assert renames == [], "the link was renamed before the refusal"
        assert src.is_symlink()
        assert list(dst_parent.iterdir()) == []

    def test_an_unverifiable_holding_entry_is_not_called_replaced(self, tmp_path, monkeypatch):
        """EXDEV: a holding entry with no captured identity was not replaced by anyone.

        The source's own identity reads fine here, so the preflight passes;
        only the parked entry's capture comes back empty (the anomaly the
        ``StagingClaim`` docstring names). The unwind cannot put it back, and
        the partial-commit text has to say what is actually known.
        """
        import memtomem.context.migrate as migrate_mod
        from memtomem.context.migrate import MigratePartialError, _stage_move

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        src = _src_tree(tmp_path)
        _exdev_always(monkeypatch)
        real_identity = migrate_mod._staging_identity

        def identity(path):
            if path.parent == src.parent and path.name.startswith(".migrate-"):
                return None
            return real_identity(path)

        monkeypatch.setattr(migrate_mod, "_staging_identity", identity)

        with pytest.raises(MigratePartialError) as exc_info:
            _stage_move(src, dst_parent / src.name, name_hint="reviewer", label="agents/reviewer")

        message = str(exc_info.value)
        assert "replaced out of band" not in message
        assert "could not be verified" in message
        parked = [p for p in src.parent.iterdir() if p.name.startswith(".migrate-")]
        assert len(parked) == 1
        assert str(parked[0]) in message
        assert (parked[0] / "agent.md").read_text(encoding="utf-8") == "source"


def test_migrate_scope_ambiguity_keeps_its_cli_text(scope_layout) -> None:
    """``str(exc)`` through the ``migrate_scope`` wrapper is the pre-#3543 text, byte for byte;
    the path-free form rides alongside for the web route."""
    from memtomem.context.migrate import PathNamingClickException, migrate_scope

    body = "---\nname: foo\ndescription: d\n---\n\nbody\n"
    shared = _write_canonical_dir(scope_layout, "agents", "project_shared", "foo", body)
    local = _write_canonical_dir(scope_layout, "agents", "project_local", "foo", body)

    with pytest.raises(PathNamingClickException) as exc_info:
        migrate_scope(
            "agents",
            "foo",
            from_scope=None,
            to_scope="user",
            project_root=scope_layout["project_root"],
            apply_=False,
        )
    assert str(exc_info.value) == (
        f"agents/foo exists in multiple scopes: project_shared ({shared.parent.resolve()}), "
        f"project_local ({local.parent.resolve()}). Pass --from <scope> to disambiguate."
    )
    assert exc_info.value.safe_message == (
        "agents/foo exists in multiple scopes: project_shared, project_local. "
        "Set from_scope to one of these scopes."
    )


# ── #3608: one probe decides, and only OURS is acted on ──────────────


class TestClaimCheck:
    """``StagingClaim.check`` tells absent, ours, replaced and unverifiable apart (#3608).

    The predecessor asked ``os.path.lexists`` and ``still_ours`` separately:
    ``lexists`` calls an unreadable entry absent, and ``still_ours`` calls a
    captured identity that cannot be re-read "not ours" — the same answer as a
    replacement, so the recovery text said "replaced" for an entry nothing
    touched.
    """

    @staticmethod
    def _claim(tmp_path: Path):
        from memtomem.context.migrate import StagingClaim

        entry = tmp_path / ".migrate-foo-1-aa.tmp"
        entry.mkdir()
        claim = StagingClaim.capture(entry)
        assert claim.identity is not None
        return claim

    def test_truth_table(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from helpers import LstatFaults

        from memtomem.context.migrate import ClaimState, StagingClaim

        faults = LstatFaults(monkeypatch)
        ours = self._claim(tmp_path)
        assert ours.check() is ClaimState.OURS
        assert ours.still_ours()

        faults.denied.add(ours.path)
        assert ours.check() is ClaimState.UNVERIFIABLE
        assert not ours.still_ours()
        faults.denied.clear()

        faults.zeroed.add(ours.path)
        assert ours.check() is ClaimState.UNVERIFIABLE
        faults.zeroed.clear()

        ours.path.rename(ours.path.with_name("aside"))
        assert ours.check() is ClaimState.ABSENT
        ours.path.mkdir()
        assert ours.check() is ClaimState.REPLACED

        never = StagingClaim(path=ours.path, identity=None)
        assert never.check() is ClaimState.UNVERIFIABLE

        # An ancestor that is a file: the path cannot exist, which is absence,
        # the mapping ``bundle._collides`` already uses.
        (tmp_path / "plain").write_text("x", encoding="utf-8")
        under_a_file = StagingClaim(path=tmp_path / "plain" / "child", identity=(1, 2))
        assert under_a_file.check() is ClaimState.ABSENT

    def test_a_zero_inode_now_is_unverifiable_not_replaced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from helpers import LstatFaults

        from memtomem.context.migrate import StagingIdentityLostError

        claim = self._claim(tmp_path)
        LstatFaults(monkeypatch).zeroed.add(claim.path)

        with pytest.raises(StagingIdentityLostError) as exc_info:
            claim.assert_still_ours("promote")

        assert "replaced out of band" not in str(exc_info.value)
        assert "cannot be verified" in str(exc_info.value)
        assert exc_info.value.cause == "unverifiable"

    def test_an_unreadable_entry_is_refused_not_waved_through(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from helpers import LstatFaults

        from memtomem.context.migrate import StagingIdentityLostError

        claim = self._claim(tmp_path)
        LstatFaults(monkeypatch).denied.add(claim.path)

        with pytest.raises(StagingIdentityLostError) as exc_info:
            claim.assert_still_ours("promote")

        assert exc_info.value.cause == "unverifiable"
        assert "replaced out of band" not in str(exc_info.value)

    def test_a_replacement_keeps_the_replaced_cause(self, tmp_path: Path) -> None:
        from memtomem.context.migrate import StagingIdentityLostError

        claim = self._claim(tmp_path)
        claim.path.rename(claim.path.with_name("aside"))
        claim.path.mkdir()

        with pytest.raises(StagingIdentityLostError, match="was replaced out of band") as info:
            claim.assert_still_ours("promote")
        assert info.value.cause == "replaced"


class TestRestoreSourceProbes:
    """``_restore_source`` renames back only an entry it has shown to be ours (#3608).

    And it returns what it last saw of that entry (#3619): ``None`` for a
    rename that happened, else the entry's ``ClaimState`` — after a failed
    rename, the check that the log line was worded from.
    """

    @staticmethod
    def _setup(tmp_path: Path):
        from memtomem.context.migrate import StagingClaim

        store = tmp_path / "store"
        store.mkdir()
        entry = store / ".migrate-foo-1-aa.tmp"
        entry.mkdir()
        (entry / "agent.md").write_text("ours\n", encoding="utf-8")
        src = tmp_path / "src-store" / "foo"
        src.parent.mkdir()
        return StagingClaim.capture(entry), src

    @staticmethod
    def _spy_rename(monkeypatch: pytest.MonkeyPatch, fail_with: OSError | None = None):
        from memtomem.context import migrate as migrate_mod

        calls: list[tuple[Path, Path]] = []
        real = migrate_mod.rename_no_replace

        def rename(a, b, **kwargs):
            calls.append((Path(a), Path(b)))
            if fail_with is not None:
                raise fail_with
            return real(a, b, **kwargs)

        monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
        return calls

    def test_an_unreadable_entry_is_not_renamed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from helpers import LstatFaults

        from memtomem.context.migrate import ClaimState, _restore_source

        claim, src = self._setup(tmp_path)
        calls = self._spy_rename(monkeypatch)
        LstatFaults(monkeypatch).denied.add(claim.path)

        outcome = _restore_source(claim, src, allow_cross_parent=True)

        assert calls == []
        assert outcome is ClaimState.UNVERIFIABLE
        assert (claim.path / "agent.md").read_text(encoding="utf-8") == "ours\n"

    def test_an_absent_entry_is_not_renamed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        from memtomem.context.migrate import ClaimState, _restore_source

        claim, src = self._setup(tmp_path)
        shutil.rmtree(claim.path)
        calls = self._spy_rename(monkeypatch)
        caplog.set_level("ERROR")

        outcome = _restore_source(claim, src, allow_cross_parent=True)

        assert outcome is ClaimState.ABSENT
        assert calls == []
        assert any("is gone" in r.getMessage() for r in caplog.records), caplog.records

    def test_an_entry_unreadable_after_a_failed_rename_is_not_called_gone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        from helpers import LstatFaults

        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import ClaimState, _restore_source

        claim, src = self._setup(tmp_path)
        faults = LstatFaults(monkeypatch)

        def rename(a, b, **kwargs):
            faults.denied.add(claim.path)
            raise PermissionError(errno.EACCES, "Permission denied", str(a))

        monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
        caplog.set_level("ERROR")

        outcome = _restore_source(claim, src, allow_cross_parent=True)

        # The post-failure check, not "refused" whatever it saw (#3619).
        assert outcome is ClaimState.UNVERIFIABLE
        messages = [r.getMessage() for r in caplog.records]
        assert not any("is gone" in m for m in messages), messages
        assert any("could not be verified" in m and str(claim.path) in m for m in messages)
        faults.denied.clear()
        assert (claim.path / "agent.md").read_text(encoding="utf-8") == "ours\n"

    def test_an_unreadable_source_gets_no_move_back_advice(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """Move-back advice writes the source path, which may be occupied when unread."""
        from helpers import LstatFaults

        from memtomem.context.migrate import ClaimState, _restore_source

        claim, src = self._setup(tmp_path)
        faults = LstatFaults(monkeypatch)
        faults.denied.add(src)
        self._spy_rename(monkeypatch, PermissionError(errno.EACCES, "denied", str(src)))
        caplog.set_level("ERROR")

        outcome = _restore_source(claim, src, allow_cross_parent=True)

        assert outcome is ClaimState.OURS
        messages = [r.getMessage() for r in caplog.records]
        assert not any("mv it back" in m for m in messages), messages
        assert any("reconcile" in m and str(claim.path) in m for m in messages), messages

    def test_an_entry_replaced_inside_a_failed_rename_is_returned_replaced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        """#3619: the caller hears what the post-failure check saw, not "refused"."""
        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import ClaimState, _restore_source

        claim, src = self._setup(tmp_path)

        def rename(a, b, **kwargs):
            claim.path.rename(claim.path.with_name("aside"))
            claim.path.mkdir()
            raise OSError(errno.EIO, "injected rename-back failure", str(a))

        monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
        caplog.set_level("ERROR")

        outcome = _restore_source(claim, src, allow_cross_parent=True)

        assert outcome is ClaimState.REPLACED
        messages = [r.getMessage() for r in caplog.records]
        assert any("now names an entry this transfer did not create" in m for m in messages)
        assert not any("preserved at" in m for m in messages), messages


def test_stage_move_unwind_after_an_identity_refusal_is_a_partial_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An identity refusal after the source was parked must not read as retryable (#3608).

    EXDEV path: the source is renamed into a holding entry beside itself, the
    fill refuses on an identity question, and a writer has recreated the source
    meanwhile, so the rename-back is refused. The artifact is parked, not where
    the user left it — the refusal's own "nothing was promoted… then retry" is
    the wrong report, and a retry would move the writer's entry instead.
    """
    from memtomem.context import migrate as migrate_mod
    from memtomem.context.migrate import (
        MigratePartialError,
        StagingIdentityLostError,
        _stage_move,
    )

    src = tmp_path / "src-store" / "foo"
    src.mkdir(parents=True)
    (src / "agent.md").write_text("original\n", encoding="utf-8")
    dst_parent = tmp_path / "dst-store"
    real_rename = migrate_mod.rename_no_replace

    def exdev_rename(a, b, **kwargs):
        if Path(a).parent != Path(b).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    def fill_refuses(holding_path, *args, **kwargs):
        src.mkdir()
        (src / "agent.md").write_text("racer\n", encoding="utf-8")
        # The baseline's signature (no ``cause``), so the cell exercises the
        # refusal on unchanged code instead of failing on construction.
        raise StagingIdentityLostError("transfer staging cannot be verified: injected.")

    monkeypatch.setattr(migrate_mod, "rename_no_replace", exdev_rename)
    monkeypatch.setattr(migrate_mod, "_stage_copy_into", fill_refuses)

    with pytest.raises(MigratePartialError) as exc_info:
        _stage_move(src, dst_parent / src.name, "foo", label="agents/foo")

    message = str(exc_info.value)
    assert "Do NOT retry" in message
    parked = [p for p in src.parent.iterdir() if p.name.startswith(".migrate-")]
    assert len(parked) == 1, parked
    assert str(parked[0]) in message
    assert (parked[0] / "agent.md").read_text(encoding="utf-8") == "original\n"
    assert (src / "agent.md").read_text(encoding="utf-8") == "racer\n"


def test_stage_move_unwind_that_restores_keeps_the_identity_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other side of #3608's rule: restored means nothing moved, so the 409 holds."""
    from memtomem.context import migrate as migrate_mod
    from memtomem.context.migrate import StagingIdentityLostError, _stage_move

    src = tmp_path / "src-store" / "foo"
    src.mkdir(parents=True)
    (src / "agent.md").write_text("original\n", encoding="utf-8")
    real_rename = migrate_mod.rename_no_replace

    def exdev_rename(a, b, **kwargs):
        if Path(a).parent != Path(b).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(a))
        return real_rename(a, b, **kwargs)

    def fill_refuses(*args, **kwargs):
        raise StagingIdentityLostError("transfer staging cannot be verified: injected.")

    monkeypatch.setattr(migrate_mod, "rename_no_replace", exdev_rename)
    monkeypatch.setattr(migrate_mod, "_stage_copy_into", fill_refuses)

    with pytest.raises(StagingIdentityLostError, match="injected"):
        _stage_move(src, tmp_path / "dst-store" / src.name, "foo", label="agents/foo")

    assert (src / "agent.md").read_text(encoding="utf-8") == "original\n"
    assert not [p for p in src.parent.iterdir() if p.name.startswith(".migrate-")]


def test_promote_of_an_absent_claim_renames_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A consumer acts only on an entry shown to be ours — absent is not that (#3608).

    Passing an absent claim through to the rename let an entry that appeared
    after the probe be promoted without its identity ever being compared.
    """
    from memtomem.context import migrate as migrate_mod
    from memtomem.context.migrate import StagingClaim, _promote_move

    entry = tmp_path / "store" / ".migrate-foo-1-aa.tmp"
    entry.parent.mkdir()
    entry.mkdir()
    claim = StagingClaim.capture(entry)
    entry.rmdir()
    calls: list[tuple[object, object]] = []
    monkeypatch.setattr(migrate_mod, "rename_no_replace", lambda a, b, **k: calls.append((a, b)))

    with pytest.raises(FileNotFoundError):
        _promote_move(claim, tmp_path / "store" / "foo")

    assert calls == []
