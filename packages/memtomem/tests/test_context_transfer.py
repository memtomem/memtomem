"""ADR-0023 — cross-project artifact transfer engine (move|copy).

Engine-level tests for :func:`memtomem.context.transfer.transfer_artifact`
(#1273, campaign #1270 item A-2). The same-root wrapper surface
(``migrate_scope`` byte-compat, CLI, MCP) is pinned by the existing
``test_context_migrate.py`` E4 matrix; this file covers what is NEW in
the engine:

- cross-project move/copy with the two-root fan-out split (discovery at
  the source root, override/render verification at the destination root);
- copy mode (source never consumed) incl. ``--as`` rename and its
  frontmatter ``name:`` rewrite;
- the reject matrix (same store, cross-project user→user, rename in
  move mode), Row-15 collision parity;
- Gate A on staged bytes incl. a secret inside ``versions/vN.md``
  (zero residue at the destination, source-anchored offending file);
- pair-lock ordering across two project roots, EXDEV fallback,
  destination-appeared-during-lock, cross-root partial-move error;
- ``needs_sync`` + exact follow-up sync command.
"""

from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import os
import pickle
import re
import shlex
import shutil
from pathlib import Path

import click
import pytest

from memtomem.context._atomic import (
    _file_lock,
    _lock_path_for,
    installed_at_from_dest,
    iter_installed_files,
)
from memtomem.context.dirty import is_asset_dirty
from memtomem.context.lockfile import Lockfile, digests_from_entry, utcnow_iso8601_z
from memtomem.context.migrate import MigratePartialError, PathNamingClickException
from memtomem.context.privacy_scan import PrivacyBlockedError
from memtomem.context.scope_resolver import canonical_artifact_dir
from memtomem.context.transfer import _carry_provenance, _ProvenancePlan, transfer_artifact

from helpers import BUDGET_TOLERANCE_S

_MANIFEST_NAME = {"agents": "agent.md", "commands": "command.md", "skills": "SKILL.md"}
_AGENT_BODY_CLEAN = "---\nname: foo\ndescription: a clean test agent\n---\n\nhello world\n"
_SKILL_BODY_CLEAN = "---\nname: foo\ndescription: a clean test skill\n---\n\nhello\n"
_SECRET_LITERAL = "AKIA1234567890ABCDEF"  # AWS-key shape — caught by privacy.enforce_write_guard


@pytest.fixture
def two_projects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Two project roots + isolated HOME for cross-project transfer tests.

    ``HOME`` / ``USERPROFILE`` both point into the sandbox so the user
    tier (``~/.memtomem``) and user-tier runtime fan-out (``~/.claude``)
    stay hermetic (``feedback_path_home_cross_platform``). Roots are
    pre-resolved so path assertions match the engine's ``.resolve()``d
    values on macOS (``/var`` → ``/private/var``).
    """
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    (proj_a / ".git").mkdir(parents=True)
    (proj_b / ".git").mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return {"a": proj_a.resolve(), "b": proj_b.resolve(), "home": home.resolve()}


def _canonical_root(layout: dict[str, Path], kind: str, scope: str, root_key: str) -> Path:
    if scope == "user":
        return layout["home"] / ".memtomem" / kind
    if scope == "project_shared":
        return layout[root_key] / ".memtomem" / kind
    if scope == "project_local":
        return layout[root_key] / ".memtomem" / f"{kind}.local"
    raise ValueError(scope)


def _write_canonical(
    layout: dict[str, Path],
    kind: str,
    scope: str,
    root_key: str,
    name: str,
    body: str,
) -> Path:
    """Write a dir-layout canonical and return the manifest path."""
    artifact_dir = _canonical_root(layout, kind, scope, root_key) / name
    artifact_dir.mkdir(parents=True, exist_ok=True)
    manifest = artifact_dir / _MANIFEST_NAME[kind]
    manifest.write_text(body, encoding="utf-8")
    return manifest


def test_stage_copy_produces_an_internal_artifact_name(tmp_path: Path) -> None:
    """Copy staging must be hidden from discovery (#2304).

    Pins the name ``_stage_copy`` really creates, not the shared helper's
    return value: a stager that goes back to spelling its own f-string is
    exactly how the destination store ended up enumerating a crashed
    transfer's leftover as a canonical agent.
    """
    from memtomem.context._names import internal_artifact_owner, is_internal_artifact_dir
    from memtomem.context.transfer import _stage_copy

    src = tmp_path / "reviewer"
    src.mkdir()
    (src / "agent.md").write_text("---\nname: reviewer\n---\nbody\n", encoding="utf-8")

    staging = _stage_copy(src, tmp_path / "dest", name_hint="reviewer").path

    assert staging.is_dir()
    assert is_internal_artifact_dir(staging.name), staging.name
    assert internal_artifact_owner(staging.name) == "reviewer"


class TestStageCopyNeverClearsTheCollider:
    """#2309: copy staging claims its name exclusively and never deletes.

    Copy mode's own staging is rebuildable, so the loss here is not its own —
    it is that the name cannot say WHOSE leftover it found. A move's staging
    under the same grammar is the only copy of an artifact, and clearing by
    name cannot tell the two apart.

    The two file-source cells are the ones that pin real behaviour rather than
    an error type: ``shutil.copy2`` onto an existing file overwrites it, and
    onto an existing DIRECTORY it copies INTO it — the hazard the old
    clear-the-leftover comment described and then handled by deleting.
    """

    @staticmethod
    def _force(monkeypatch, *hexes: str) -> None:
        from memtomem.context import migrate as migrate_mod

        remaining = list(hexes)

        def fake_token_hex(_n: int) -> str:
            return remaining.pop(0) if len(remaining) > 1 else remaining[0]

        monkeypatch.setattr(migrate_mod.os, "getpid", lambda: 424242)
        monkeypatch.setattr(migrate_mod.secrets, "token_hex", fake_token_hex)

    @staticmethod
    def _staged(dst_parent: Path, hexpart: str) -> Path:
        return dst_parent / f".migrate-reviewer-424242-{hexpart}.tmp"

    @pytest.mark.parametrize(
        ("collider", "src_kind"),
        [
            ("file", "file"),
            ("dir", "file"),
            ("dir", "dir"),
            ("file", "dir"),
        ],
    )
    def test_refuses_and_keeps_both_sides(self, tmp_path, monkeypatch, collider, src_kind):
        from memtomem.context.migrate import TransferStagingBusyError
        from memtomem.context.transfer import _stage_copy

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        self._force(monkeypatch, "aaaaaaaa")
        planted = self._staged(dst_parent, "aaaaaaaa")
        if collider == "file":
            planted.write_text("leftover", encoding="utf-8")
        else:
            planted.mkdir()
            (planted / "agent.md").write_text("leftover", encoding="utf-8")

        if src_kind == "file":
            src = tmp_path / "reviewer.md"
            src.write_text("source", encoding="utf-8")
        else:
            src = tmp_path / "reviewer"
            src.mkdir()
            (src / "agent.md").write_text("source", encoding="utf-8")

        with pytest.raises(TransferStagingBusyError):
            _stage_copy(src, dst_parent, name_hint="reviewer")

        if collider == "file":
            assert planted.read_text(encoding="utf-8") == "leftover"
        else:
            assert sorted(p.name for p in planted.iterdir()) == ["agent.md"]
            assert (planted / "agent.md").read_text(encoding="utf-8") == "leftover"
        assert sorted(p.name for p in dst_parent.iterdir()) == [planted.name]
        # The copy source is never consumed, collision or not.
        assert src.exists()

    @pytest.mark.requires_symlinks
    def test_refuses_a_dangling_symlink_collider(self, tmp_path, monkeypatch):
        from memtomem.context.migrate import TransferStagingBusyError
        from memtomem.context.transfer import _stage_copy

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        self._force(monkeypatch, "aaaaaaaa")
        planted = self._staged(dst_parent, "aaaaaaaa")
        planted.symlink_to(tmp_path / "nowhere")
        assert not planted.exists() and planted.is_symlink()
        src = tmp_path / "reviewer.md"
        src.write_text("source", encoding="utf-8")

        with pytest.raises(TransferStagingBusyError):
            _stage_copy(src, dst_parent, name_hint="reviewer")

        assert planted.is_symlink()
        assert src.read_text(encoding="utf-8") == "source"

    def test_retries_once_onto_a_fresh_suffix(self, tmp_path, monkeypatch):
        from memtomem.context.transfer import _stage_copy

        dst_parent = tmp_path / "dest"
        dst_parent.mkdir()
        self._force(monkeypatch, "aaaaaaaa", "bbbbbbbb")
        planted = self._staged(dst_parent, "aaaaaaaa")
        planted.mkdir()
        (planted / "agent.md").write_text("leftover", encoding="utf-8")
        src = tmp_path / "reviewer"
        src.mkdir()
        (src / "agent.md").write_text("source", encoding="utf-8")

        staging = _stage_copy(src, dst_parent, name_hint="reviewer").path

        assert staging == self._staged(dst_parent, "bbbbbbbb")
        assert (staging / "agent.md").read_text(encoding="utf-8") == "source"
        assert (planted / "agent.md").read_text(encoding="utf-8") == "leftover"

    @pytest.mark.requires_symlinks
    def test_remove_staging_unlinks_an_owned_link_without_touching_its_target(self, tmp_path):
        """``_stage_copy`` can produce a LINK, so cleanup must handle one.

        ``exists()`` and ``is_dir()`` both follow links: a link to a directory
        would reach ``rmtree``, which refuses one, and a dangling link answers
        False to ``exists()`` and would be skipped entirely.

        Driven through the claim-aware discard (#2314) rather than the removal
        ladder alone, because that is what every cleanup site now calls: the
        identity is read with ``lstat``, so a link's own identity — not its
        target's — is what the check compares.
        """
        from memtomem.context.migrate import StagingClaim, _discard_claimed_staging

        target = tmp_path / "target"
        target.mkdir()
        (target / "keep.md").write_text("keep", encoding="utf-8")
        staging = tmp_path / ".migrate-reviewer-424242-aaaaaaaa.tmp"
        staging.symlink_to(target)

        _discard_claimed_staging(StagingClaim.capture(staging))

        assert not staging.is_symlink()
        assert (target / "keep.md").read_text(encoding="utf-8") == "keep"


def _write_versions(artifact_dir: Path, body: str) -> Path:
    """Seed a minimal ADR-0022 version store inside *artifact_dir*."""
    versions = artifact_dir / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    snapshot = versions / "v1.md"
    snapshot.write_text(body, encoding="utf-8")
    (artifact_dir / "versions.json").write_text(
        '{"versions": {"v1": {}}, "labels": {}}', encoding="utf-8"
    )
    return snapshot


# ── cross-project move ───────────────────────────────────────────────


def test_move_cross_project_shared_to_shared(two_projects):
    """Move A→B (both project_shared): bytes land at B, src + lock entry gone at A.

    ``versions/`` + ``versions.json`` live inside the artifact dir and
    must travel implicitly with the move.
    """
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    _write_versions(src_manifest.parent, _AGENT_BODY_CLEAN)
    Lockfile.at(two_projects["a"]).upsert_entry(
        "agents", "foo", wiki_commit="abc123", installed_at=utcnow_iso8601_z()
    )

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
        apply_=True,
    )

    assert result.transferred is True
    assert result.mode == "move"
    assert result.dst_name == "foo"
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    assert (dst_dir / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert (dst_dir / "versions" / "v1.md").is_file()
    assert (dst_dir / "versions.json").is_file()
    assert not src_manifest.parent.exists()
    # Source project's lock.json entry dropped (#1123 B4-1, root-qualified).
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is None
    # Exact follow-up sync command, cd-prefixed into the destination project.
    assert result.needs_sync is True
    expected = (
        f"cd {shlex.quote(str(two_projects['b']))} "
        "&& mm context sync --include=agents --scope project_shared"
    )
    assert result.sync_command == expected


def test_move_two_root_fanout_split_override_verifies_at_destination(two_projects):
    """ADR-0023 §4 regression — project_shared→project_shared across two roots.

    Stale fan-out discovery must walk the SOURCE root; override/render
    verification must resolve at the DESTINATION root (the override
    travels inside the artifact dir). The claude override bytes match the
    seeded source runtime file, so a correct two-root split removes it
    with NO ``.bak`` snapshot. A single-root implementation either misses
    the stale file entirely (discovery at dst) or fails override
    resolution and snapshots a spurious ``.bak`` (verification at src).
    """
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    override_bytes = "OVERRIDE CONTENT for claude — not the generator render\n"
    override = src_manifest.parent / "overrides" / "claude.md"
    override.parent.mkdir(parents=True)
    override.write_text(override_bytes, encoding="utf-8")
    stale_target = two_projects["a"] / ".claude" / "agents" / "foo.md"
    stale_target.parent.mkdir(parents=True)
    stale_target.write_text(override_bytes, encoding="utf-8")

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
        apply_=True,
    )

    # POSITIVE: stale source-root fan-out removed, byte-verified via the
    # override now living at the destination root.
    assert not stale_target.exists()
    assert stale_target in result.fanout_cleaned
    # NEGATIVE: in-sync target ⇒ no divergence snapshot anywhere.
    assert result.fanout_backed_up == []
    assert list(stale_target.parent.glob("*.bak")) == []
    # Override travelled with the artifact dir.
    dst_override = (
        _canonical_root(two_projects, "agents", "project_shared", "b")
        / "foo"
        / "overrides"
        / "claude.md"
    )
    assert dst_override.read_text(encoding="utf-8") == override_bytes
    # Destination fan-out is NOT generated by the move.
    assert not (two_projects["b"] / ".claude" / "agents" / "foo.md").exists()


def test_move_dry_run_apply_parity_and_no_mutation(two_projects):
    """Dry-run previews the same fan-out selection apply removes, mutating nothing."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    stale_target = two_projects["a"] / ".claude" / "agents" / "foo.md"
    stale_target.parent.mkdir(parents=True)
    stale_target.write_text("hand-edited divergent body\n", encoding="utf-8")

    kwargs = dict(
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
    )
    preview = transfer_artifact("agents", "foo", apply_=False, **kwargs)

    assert preview.transferred is False
    assert preview.fanout_planned == [stale_target]
    assert preview.needs_sync is True and preview.sync_command is not None
    # No mutation: src intact, dst absent, no staging residue.
    assert src_manifest.is_file()
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert not (dst_root / "foo").exists()
    assert not list(dst_root.glob(".migrate-*")) if dst_root.exists() else True

    applied = transfer_artifact("agents", "foo", apply_=True, **kwargs)
    # Parity: apply acted on exactly the previewed targets (diverged ⇒
    # snapshotted first, then removed).
    assert applied.fanout_cleaned == preview.fanout_planned
    assert applied.fanout_backed_up == [stale_target.with_name("foo.md.bak")]


# ── copy mode ────────────────────────────────────────────────────────


def test_copy_keeps_source_lock_entry_and_fanout(two_projects):
    """Copy A→B: source bytes, lock.json entry, and runtime fan-out all untouched."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    Lockfile.at(two_projects["a"]).upsert_entry(
        "agents", "foo", wiki_commit="abc123", installed_at=utcnow_iso8601_z()
    )
    fanout = two_projects["a"] / ".claude" / "agents" / "foo.md"
    fanout.parent.mkdir(parents=True)
    fanout.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
    )

    assert result.transferred is True
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "foo" / "agent.md"
    )
    assert dst_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # Source side fully untouched.
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is not None
    assert fanout.is_file()
    # Copy never plans/cleans fan-out. The destination gains no lock.json
    # entry here either: this legacy-shaped entry (abbreviated pin, no
    # digests) fails the A-4 carry gates — see the provenance section below
    # for the carried cases.
    assert result.fanout_cleaned == [] and result.fanout_backed_up == []
    assert result.provenance == "not_carried"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None


def test_copy_as_rename_rewrites_frontmatter_name(two_projects):
    """``--as`` rewrites the staged manifest's ``name:`` so dst sync fans out as bar."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    assert result.dst_name == "bar"
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "bar" / "agent.md"
    )
    text = dst_manifest.read_text(encoding="utf-8")
    assert text == _AGENT_BODY_CLEAN.replace("name: foo", "name: bar")
    assert result.notes == ()  # no overrides → no caveat
    # Source keeps its original name line.
    src_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "a") / "foo" / "agent.md"
    )
    assert "name: foo" in src_manifest.read_text(encoding="utf-8")


def test_copy_as_rename_without_name_key_is_noop(two_projects):
    """No frontmatter ``name:`` key → bytes copied verbatim (dir-name fallback)."""
    body = "---\ndescription: nameless agent\n---\n\nbody\n"
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", body)

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "bar" / "agent.md"
    )
    assert dst_manifest.read_text(encoding="utf-8") == body


def test_copy_as_rename_bom_prefixed_manifest(two_projects):
    """Codex review fold — a leading BOM must not defeat the rename rewrite.

    The canonical parsers strip one UTF-8 BOM before matching frontmatter
    (``agents._parse_canonical_agent_text``, #1229), so a BOM-prefixed
    copy that silently skipped the rewrite would promote under ``bar/``
    while still PARSING as ``foo`` — the exact destination collision the
    rewrite exists to close. The BOM itself is preserved verbatim.
    """
    from memtomem.context.agents import parse_canonical_agent

    _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", "\ufeff" + _AGENT_BODY_CLEAN
    )

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "bar" / "agent.md"
    )
    raw = dst_manifest.read_bytes().decode("utf-8")
    assert raw.startswith("\ufeff---")  # BOM preserved
    assert "name: bar" in raw and "name: foo" not in raw
    # The real parser — the collision vector — sees the new name.
    assert parse_canonical_agent(dst_manifest, layout="dir").name == "bar"


def test_copy_as_rename_crlf_manifest_preserves_endings(two_projects):
    """CRLF manifests rename too, with every line ending preserved verbatim.

    Same parser-tolerance family as the BOM case (#1229): the parser
    normalizes CRLF before matching, so detection must tolerate it — but
    the rewrite must not normalize the file as a side effect (read/write
    go through bytes, no universal-newline translation).
    """
    from memtomem.context.agents import parse_canonical_agent

    crlf_body = _AGENT_BODY_CLEAN.replace("\n", "\r\n")
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    # Seed via bytes, not write_text: text-mode writing translates "\n" to
    # os.linesep, which on Windows turns the intended "\r\n" into "\r\r\n"
    # (caught by CI — the engine handled even that, but the assertions pin
    # exact CRLF endings).
    src_manifest.write_bytes(crlf_body.encode("utf-8"))
    assert src_manifest.read_bytes().decode("utf-8") == crlf_body

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "bar" / "agent.md"
    )
    raw = dst_manifest.read_bytes().decode("utf-8")
    assert "name: bar\r\n" in raw and "name: foo" not in raw
    # Untouched lines keep their CRLF endings — no silent normalization.
    assert "description: a clean test agent\r\n" in raw
    assert "\n" not in raw.replace("\r\n", "")  # every newline is CRLF
    assert parse_canonical_agent(dst_manifest, layout="dir").name == "bar"


def test_copy_as_rename_multiple_name_keys_refuses(two_projects):
    """Degenerate frontmatter (two ``name:`` keys) refuses loudly, zero residue."""
    body = "---\nname: foo\nname: stale\ndescription: d\n---\n\nbody\n"
    src_manifest = _write_canonical(two_projects, "agents", "project_shared", "a", "foo", body)

    with pytest.raises(click.ClickException, match="2 'name:' lines"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="copy",
            apply_=True,
            new_name="bar",
        )

    assert src_manifest.read_text(encoding="utf-8") == body
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert not (dst_root / "bar").exists()
    assert not list(dst_root.glob(".migrate-*"))


def test_copy_as_rename_with_overrides_emits_note(two_projects):
    """Overrides travel verbatim on rename; the result carries a review note."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    override = src_manifest.parent / "overrides" / "claude.md"
    override.parent.mkdir(parents=True)
    override_bytes = "---\nname: foo\n---\n\noverride body\n"
    override.write_text(override_bytes, encoding="utf-8")

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    assert len(result.notes) == 1 and "overrides" in result.notes[0]
    dst_override = (
        _canonical_root(two_projects, "agents", "project_shared", "b")
        / "bar"
        / "overrides"
        / "claude.md"
    )
    # NOT rewritten — verbatim-by-contract.
    assert dst_override.read_text(encoding="utf-8") == override_bytes


def test_copy_as_rename_dry_run_previews_overrides_note(two_projects):
    """The plan the user confirms must carry the same overrides caveat the
    apply prints — notes used to be computed on the apply path only, so the
    dry-run stayed silent about exactly the review work the user was about
    to sign up for (T2-6)."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    override = src_manifest.parent / "overrides" / "claude.md"
    override.parent.mkdir(parents=True)
    override.write_text("---\nname: foo\n---\n\noverride body\n", encoding="utf-8")

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=False,
        new_name="bar",
    )

    assert result.transferred is False
    assert len(result.notes) == 1 and "overrides" in result.notes[0]
    # Dry-run wrote nothing.
    assert not (_canonical_root(two_projects, "agents", "project_shared", "b") / "bar").exists()


def test_copy_as_rename_dry_run_without_overrides_has_no_note(two_projects):
    """Apply-parity in the other direction: no overrides → the preview must
    not invent a caveat."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=False,
        new_name="bar",
    )

    assert result.notes == ()


def test_partial_move_message_project_local_omits_noop_sync_hint():
    """A ``project_local`` destination has no runtime fan-out (ADR-0011 §3),
    so the partial-move remediation must not tell the user to run the
    NO_FANOUT no-op ``mm context sync --include=agents --scope project_local`` — while the
    real warning (stale-source fan-out) stays intact. Covers both the
    same-root (migrate wording) and cross-root (transfer wording) branches."""
    from memtomem.context.transfer import _partial_move_message

    # Build the expected clause from the SAME Path object — the message embeds
    # str(src_path), which is backslash-joined on Windows, so a literal POSIX
    # string here fails on windows-latest only (the #1325/#838 trap class).
    src = Path("/src/agents/foo")
    for cross_root in (False, True):
        msg = _partial_move_message(
            "agents",
            "foo",
            src,
            Path("/dst/agents.local/foo"),
            "project_shared",
            "project_local",
            18,
            cross_root,
            None,
        )
        assert "--scope project_local" not in msg, msg
        assert "then run" not in msg, msg
        assert f"Remove {src} manually." in msg
        assert "do NOT run `mm context sync --include=agents --scope project_shared`" in msg

    # Fan-out-bearing destinations keep the follow-up instruction verbatim.
    kept = _partial_move_message(
        "agents",
        "foo",
        Path("/src/agents/foo"),
        Path("/dst/agents/foo"),
        "project_shared",
        "user",
        18,
        True,
        "mm context sync --include=agents --scope user",
    )
    assert "then run `mm context sync --include=agents --scope user`" in kept


@pytest.mark.parametrize("kind", ["agents", "commands", "skills"])
@pytest.mark.parametrize("cross_root", [False, True])
def test_partial_move_message_names_the_kind_in_every_command(kind, cross_root):
    """Without ``--include`` a sync pushes no artifact and rewrites CLAUDE.md (#4499)."""
    from memtomem.context.transfer import _partial_move_message

    msg = _partial_move_message(
        kind,
        "foo",
        Path("/src/foo"),
        Path("/dst/foo"),
        "project_shared",
        "user",
        18,
        cross_root,
        None,
    )
    assert re.findall(r"`(mm context sync[^`]*)`", msg) == [
        f"mm context sync --include={kind} --scope user",
        f"mm context sync --include={kind} --scope project_shared",
    ]


def test_copy_flat_layout_cross_project_as_rename(two_projects):
    """Flat-layout canonical copies as a flat file; rename rewrites its frontmatter."""
    src_root = _canonical_root(two_projects, "agents", "project_shared", "a")
    src_root.mkdir(parents=True)
    flat = src_root / "foo.md"
    flat.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        new_name="bar",
    )

    assert result.layout == "flat"
    dst_flat = _canonical_root(two_projects, "agents", "project_shared", "b") / "bar.md"
    assert dst_flat.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN.replace(
        "name: foo", "name: bar"
    )
    assert flat.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN


# ── reject matrix + collision ────────────────────────────────────────


def test_rename_rejected_in_move_mode(two_projects):
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(click.ClickException, match="copy mode only"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
            new_name="bar",
        )


def test_reject_same_root_same_scope_copy(two_projects):
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(PathNamingClickException) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["a"],
            to_scope="project_shared",
            mode="copy",
            apply_=True,
        )
    store = canonical_artifact_dir("agents", "project_shared", two_projects["a"])
    assert exc_info.value.message == (
        f"source and destination resolve to the same canonical store ({store}); "
        "same-(project, tier) transfer is not supported (a rename/duplicate verb is "
        "out of scope for ADR-0023)."
    )
    assert exc_info.value.safe_message == (
        "the source (project_shared) and destination (project_shared) resolve to the same "
        "canonical store; choose a destination backed by a different store."
    )


def test_reject_same_root_same_scope_move_keeps_noop_literal(two_projects):
    """Same-root move keeps migrate_scope's historical no-op literal (byte-compat)."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(click.ClickException) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["a"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )
    assert exc_info.value.message == "agents/foo is already at scope='project_shared' (no-op)."


def test_reject_cross_project_user_to_user(two_projects):
    """User tier is global — cross-project user→user resolves to one store."""
    _write_canonical(two_projects, "agents", "user", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(PathNamingClickException) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="user",
            dst_project_root=two_projects["b"],
            to_scope="user",
            mode="copy",
            apply_=True,
        )
    store = canonical_artifact_dir("agents", "user", None)
    assert exc_info.value.message == (
        f"user tier is global — agents/foo already lives in the shared user store ({store}); "
        "cross-project user→user transfer has nothing to move or copy."
    )
    assert exc_info.value.safe_message == (
        "agents/foo is already in the global user tier; choose a project tier as the destination."
    )


def test_ambiguous_source_keeps_cli_text_and_carries_scopes(two_projects):
    """Discovery's ambiguity refusal: CLI text unchanged, public form path-free (#3543)."""
    shared = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    local = _write_canonical(two_projects, "agents", "project_local", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(PathNamingClickException) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope=None,
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="copy",
            apply_=False,
        )
    assert exc_info.value.message == (
        f"agents/foo exists in multiple scopes: project_shared ({shared.parent.resolve()}), "
        f"project_local ({local.parent.resolve()}). Pass --from <scope> to disambiguate."
    )
    assert exc_info.value.safe_message == (
        "agents/foo exists in multiple scopes: project_shared, project_local. "
        "Set from_scope to one of these scopes."
    )


def test_path_naming_refusal_survives_copy_and_pickle():
    """``safe_message`` is keyword-only with a default, so ``type(exc)(*exc.args)`` rebuilds."""
    exc = PathNamingClickException("cli text /abs/path", safe_message="public text")
    for clone in (copy.copy(exc), pickle.loads(pickle.dumps(exc))):
        assert type(clone) is PathNamingClickException
        assert clone.message == "cli text /abs/path"
        assert clone.safe_message == "public text"


def test_project_scope_requires_root(two_projects):
    _write_canonical(two_projects, "agents", "user", "a", "foo", _AGENT_BODY_CLEAN)
    with pytest.raises(click.ClickException, match="requires dst_project_root"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=None,
            from_scope="user",
            dst_project_root=None,
            to_scope="project_shared",
            mode="copy",
            apply_=True,
        )


def test_collision_at_destination_hard_fails(two_projects):
    """Row-15 parity: existing destination always refuses, no force valve."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    occupant = _write_canonical(
        two_projects, "agents", "project_shared", "b", "foo", "---\nname: foo\n---\n\nmine\n"
    )

    with pytest.raises(click.ClickException, match="destination already exists"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="copy",
            apply_=True,
        )

    # Occupant untouched, source untouched.
    assert "mine" in occupant.read_text(encoding="utf-8")
    assert src_manifest.is_file()


# ── Gate A on staged bytes ───────────────────────────────────────────


def test_gate_a_versions_secret_copy_blocks_zero_residue(two_projects):
    """A secret in a frozen ``versions/v1.md`` blocks a shared landing (copy).

    The error names the SOURCE-anchored offending file (the staging path
    is transient), and the destination keeps zero residue — no artifact
    dir, no staging leftovers.
    """
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    secret_body = f"---\nname: foo\n---\n\napi_key={_SECRET_LITERAL}\n"
    snapshot = _write_versions(src_manifest.parent, secret_body)

    with pytest.raises(PrivacyBlockedError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="copy",
            apply_=True,
        )

    message = str(exc_info.value)
    assert str(snapshot) in message, message  # source-anchored, not the staging path
    assert ".migrate-" not in message
    # Zero residue at the destination; source intact.
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert not (dst_root / "foo").exists()
    assert not list(dst_root.glob(".migrate-*"))
    assert snapshot.read_text(encoding="utf-8") == secret_body


def test_gate_a_versions_secret_move_rolls_back(two_projects):
    """Move variant: Gate A block re-renames staging back to the source."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    secret_body = f"---\nname: foo\n---\n\napi_key={_SECRET_LITERAL}\n"
    snapshot = _write_versions(src_manifest.parent, secret_body)

    with pytest.raises(PrivacyBlockedError):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    # Source restored in full (manifest + version snapshot).
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert snapshot.read_text(encoding="utf-8") == secret_body
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert not (dst_root / "foo").exists()
    assert not list(dst_root.glob(".migrate-*"))


def test_gate_a_not_run_for_project_local_destination(two_projects):
    """Secret-bearing artifact may land in project_local (no scan, no fan-out)."""
    src_manifest = _write_canonical(
        two_projects,
        "agents",
        "project_shared",
        "a",
        "foo",
        f"---\nname: foo\n---\n\napi_key={_SECRET_LITERAL}\n",
    )

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_local",
        mode="copy",
        apply_=True,
    )

    assert result.transferred is True
    assert result.needs_sync is False and result.sync_command is None
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_local", "b") / "foo" / "agent.md"
    )
    assert _SECRET_LITERAL in dst_manifest.read_text(encoding="utf-8")
    assert src_manifest.is_file()


# ── locking / races / EXDEV ──────────────────────────────────────────


def test_pair_lock_held_across_both_roots_sorted(two_projects, monkeypatch):
    """Both projects' sidecar locks are taken, in global sorted(str) order."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)

    acquired: list[Path] = []
    real = _file_lock

    def logging_lock(lock_path: Path, *, timeout: float | None = None):
        acquired.append(lock_path)
        return real(lock_path, timeout=timeout)

    # ADR-0030 §6: transfer now serializes via the name-keyed
    # ``acquire_canonical_locks`` (``_canonical_txn`` namespace), not the
    # path-keyed ``migrate._acquire_pair_lock``.
    monkeypatch.setattr("memtomem.context._canonical_txn._file_lock", logging_lock)

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
    )

    # Name-keyed lock identity: ``<store>/.foo.lock`` regardless of layout.
    src_lock = _lock_path_for(two_projects["a"] / ".memtomem" / "agents" / "foo")
    dst_lock = _lock_path_for(two_projects["b"] / ".memtomem" / "agents" / "foo")
    assert acquired == sorted([src_lock, dst_lock], key=str)


def test_destination_appeared_during_lock(two_projects, monkeypatch):
    """Racer creating dst between preview and lock acquire → refuse, no residue."""
    import memtomem.context.transfer as transfer_mod

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    real_locks = transfer_mod.acquire_canonical_locks

    @contextlib.contextmanager
    def racing_locks(specs, *, timeout: float | None = None):
        with real_locks(specs, timeout=timeout):
            dst_dir.mkdir(parents=True)
            (dst_dir / "agent.md").write_text("---\nname: foo\n---\n\nracer\n", encoding="utf-8")
            yield

    monkeypatch.setattr(transfer_mod, "acquire_canonical_locks", racing_locks)

    with pytest.raises(click.ClickException, match="appeared during lock acquire"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    # Source untouched (the refusal fired before staging); racer's dst intact.
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert "racer" in (dst_dir / "agent.md").read_text(encoding="utf-8")
    assert not list(dst_dir.parent.glob(".migrate-*"))


def _racing_scan_creating_dst(transfer_mod, dst_dir: Path):
    """A ``scan_artifact_tree`` wrapper that creates *dst_dir* as a side effect.

    The scan runs between the in-lock ``dst_path.exists()`` check and
    ``_promote_move`` — so this reproduces the TOCTOU where an external writer
    (one not holding our sidecar lock) creates the destination in that window
    (#1385 finding 3). Delegates to the real scan so a clean staging tree still
    reports no privacy block.
    """
    real_scan = transfer_mod.scan_artifact_tree

    def racing_scan(staging, **kwargs):
        result = real_scan(staging, **kwargs)
        if not dst_dir.exists():
            dst_dir.mkdir(parents=True)
            (dst_dir / "agent.md").write_text("---\nname: foo\n---\n\nracer\n", encoding="utf-8")
        return result

    return racing_scan


@pytest.mark.parametrize("mode", ["copy", "move"])
def test_destination_appeared_during_promote(two_projects, monkeypatch, mode):
    """dst created in the window between the in-lock check and the promote →
    typed ``TransferCollisionError`` (web 409 / clean CLI ``ClickException``),
    NOT a bare ``FileExistsError`` that ``_classify_exception`` maps to a 500 /
    the CLI dumps as a traceback. #1385 finding 3 — pins BOTH promote call
    sites (copy at transfer.py:911, move at :950)."""
    import memtomem.context.transfer as transfer_mod
    from memtomem.context.transfer import TransferCollisionError

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    monkeypatch.setattr(
        transfer_mod, "scan_artifact_tree", _racing_scan_creating_dst(transfer_mod, dst_dir)
    )

    with pytest.raises(TransferCollisionError, match="appeared during promote"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode=mode,
            apply_=True,
        )

    # Rollback ran (it lives in the outer ``except BaseException``): the racer's
    # dst is intact, the source bytes are recovered, and no staging residue.
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert "racer" in (dst_dir / "agent.md").read_text(encoding="utf-8")
    assert not list(dst_dir.parent.glob(".migrate-*"))


# ── #2312: promote and rollback refuse an occupant, never replace it ─
#
# The race above plants its occupant during ``scan_artifact_tree``, which
# runs BEFORE the promote's own guard. That timing cannot tell a no-replace
# rename from a check-then-replace: the old ``dst.exists()`` refused those
# cells too. The seams below plant the occupant INSIDE a wrapper around the
# rename primitive, i.e. after every check has already run and passed —
# the only window where the two implementations differ.


def _plant(path: Path, shape: str) -> None:
    """Create *shape* at *path* — the three shapes ``exists()`` mishandles."""
    if shape == "file":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("occupant bytes\n", encoding="utf-8")
    elif shape == "empty_dir":
        # POSIX ``rename`` REPLACES an empty directory; only a no-replace
        # rename refuses one.
        path.mkdir(parents=True)
    elif shape == "dangling_symlink":
        # ``Path.exists()`` follows the link and answers False, so a check
        # never saw this one at all.
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(path.parent / "no-such-target")
    else:  # pragma: no cover - guards the parametrization itself
        raise ValueError(shape)


def _assert_intact(path: Path, shape: str) -> None:
    """The planted entry is still exactly what was planted."""
    if shape == "file":
        assert path.is_file() and not path.is_symlink()
        assert path.read_text(encoding="utf-8") == "occupant bytes\n"
    elif shape == "empty_dir":
        assert path.is_dir() and not path.is_symlink()
        assert list(path.iterdir()) == []
    elif shape == "dangling_symlink":
        assert path.is_symlink(), f"{path} is no longer a symlink"
        assert not path.exists(), "the link should still be dangling"
        assert Path(os.readlink(path)).name == "no-such-target"


def _plant_at_rename(module, target: Path, shape: str, calls: list[Path]):
    """Wrap *module*'s rename primitive to plant *shape* at *target*.

    The occupant appears immediately before the real primitive runs, so it
    is created strictly AFTER any pre-check the caller performed — the
    check-to-act window itself. Only the call whose destination is
    *target* is intercepted; the staging claim shares the primitive.
    """
    real = module.rename_no_replace

    def wrapper(src, dst, **kwargs):
        if Path(dst) == target:
            calls.append(Path(dst))
            if not os.path.lexists(target):
                _plant(target, shape)
        return real(src, dst, **kwargs)

    return wrapper


#: What a usurper leaves at a FLAT staging pathname: a manifest of its own,
#: with a name that is not the one this transfer is landing. Opaque bytes would
#: not do — the rewrite skips a file with no frontmatter, which would hide
#: whether the pre-read check ran.
_THEIR_FLAT_BYTES = "---\nname: theirs\ndescription: not ours\n---\n\ntheirs\n"


def _usurp_staging(dst_root: Path, shape: str = "dir") -> tuple[Path, Path]:
    """Replace the in-flight ``.migrate-*`` entry under *dst_root* out of band.

    Renames the entry the transfer claimed aside and creates a foreign one at
    the same pathname, returning ``(pathname, aside)``. This is the #2314
    actor: it must know a name carrying our pid and 32 bits of randomness
    generated moments earlier, so it is external and targeted — the cells
    below simulate it rather than claiming an in-tree writer does this.

    *shape* follows the staging entry being replaced: a DIR-layout artifact
    stages as a directory, a flat one stages as a single file. Matching it
    keeps the simulation faithful, and it keeps the assertions off directory
    permissions — inspecting a planted directory needs its owner-exec bit,
    which depends on the ambient umask and therefore on what else ran in the
    same worker.
    """
    staged = [p for p in dst_root.glob(".migrate-*") if not p.name.endswith(".aside")]
    assert len(staged) == 1, staged
    path = staged[0]
    aside = path.with_name(path.name + ".aside")
    path.rename(aside)
    if shape == "dir":
        path.mkdir()
        path.chmod(0o700)  # umask-independent; see the docstring
        (path / "theirs.md").write_text("theirs", encoding="utf-8")
    else:
        path.write_text(_THEIR_FLAT_BYTES, encoding="utf-8")
    return path, aside


def _assert_replacement_survived(staged: Path) -> None:
    """The foreign entry is still exactly what the usurper left there.

    Byte-for-byte, not merely present. For the flat shape that is what makes
    the pre-read identity check observable: drop it and the rewrite reads the
    usurper's frontmatter, renames it to OUR destination name and writes the
    result back over their file — the transfer still fails afterwards, on a
    later guard and with the same exception type, so an assertion that only
    checked the exception would stay green while a stranger's artifact was
    being edited.
    """
    if staged.is_dir():
        assert (staged / "theirs.md").read_text(encoding="utf-8") == "theirs"
    else:
        assert staged.read_text(encoding="utf-8") == _THEIR_FLAT_BYTES


class TestReplacedStagingIsNeitherRemovedNorPromoted:
    """#2314: cleanup and promotion act on the OBJECT the claim created.

    Sibling of the migrate-level cells in ``test_context_migrate.py``; these
    drive the whole engine so the rollback ladders — the ones that decide
    between removing staging, renaming it back, and preserving it — are the
    code under test rather than the primitive.
    """

    @staticmethod
    def _usurp_at_gate_a(monkeypatch, dst_root: Path, seen: list[tuple[Path, Path]]):
        """Replace staging in the instant Gate A refuses, before the rollback."""
        import memtomem.context.transfer as transfer_mod

        real = transfer_mod.raise_or_collect

        def wrapper(*args, **kwargs):
            if not seen:
                seen.append(_usurp_staging(dst_root))
            return real(*args, **kwargs)

        monkeypatch.setattr(transfer_mod, "raise_or_collect", wrapper)

    def test_copy_rollback_leaves_a_replacement_alone(self, two_projects, monkeypatch):
        src_manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        _write_versions(src_manifest.parent, f"---\nname: foo\n---\n\nkey={_SECRET_LITERAL}\n")
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        seen: list[tuple[Path, Path]] = []
        self._usurp_at_gate_a(monkeypatch, dst_root, seen)

        with pytest.raises(PrivacyBlockedError):
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="copy",
                apply_=True,
            )

        staged, aside = seen[0]
        _assert_replacement_survived(staged)
        assert (aside / "agent.md").exists(), "our own staging survived under its new name"
        assert not (dst_root / "foo").exists()
        # The source was never consumed by a copy, replacement or not.
        assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    def test_move_rollback_does_not_rename_a_replacement_back_onto_src(
        self, two_projects, monkeypatch, caplog
    ):
        """The rename-back is a CONSUMER, so it needs the same identity gate.

        Move staging IS the artifact — the source is gone from disk — so a
        rollback that renames the pathname back would put a stranger's entry on
        the canonical source path and leave the real artifact lost under the
        name the usurper gave it. Nothing is moved and nothing is deleted; the
        state is a PARTIAL transfer, not the retryable refusal the identity
        error describes: the artifact is missing from both ends, so the caller
        is told to look for it rather than to try again (#2314 round 2).
        """
        import logging as _logging

        src_manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_dir = src_manifest.parent
        _write_versions(src_dir, f"---\nname: foo\n---\n\nkey={_SECRET_LITERAL}\n")
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        seen: list[tuple[Path, Path]] = []
        self._usurp_at_gate_a(monkeypatch, dst_root, seen)
        caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

        with pytest.raises(MigratePartialError) as exc_info:
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="move",
                apply_=True,
            )

        # The reported failure is the unaccounted-for artifact, not the Gate A
        # block that sent us into the rollback: an artifact missing from both
        # ends outranks whatever triggered the attempt.
        assert "Do NOT retry" in exc_info.value.message
        assert isinstance(exc_info.value.__cause__, PrivacyBlockedError)
        staged, aside = seen[0]
        assert (staged / "theirs.md").read_text(encoding="utf-8") == "theirs"
        assert not src_dir.exists(), "the same-fs stage consumed the source"
        assert (aside / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "no longer names the entry this transfer created" in m and str(staged) in m
            for m in messages
        ), messages

    def test_promote_refuses_a_replacement_end_to_end(self, two_projects, monkeypatch):
        """Gate A scanned OUR entry; the promote must not publish another one."""
        import memtomem.context.transfer as transfer_mod
        from memtomem.context.migrate import StagingIdentityLostError

        _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_scan = transfer_mod.scan_artifact_tree
        seen: list[tuple[Path, Path]] = []

        def scan_then_usurp(*args, **kwargs):
            result = real_scan(*args, **kwargs)
            seen.append(_usurp_staging(dst_root))
            return result

        monkeypatch.setattr(transfer_mod, "scan_artifact_tree", scan_then_usurp)

        with pytest.raises(StagingIdentityLostError, match="was replaced out of band"):
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="copy",
                apply_=True,
            )

        staged, aside = seen[0]
        assert not (dst_root / "foo").exists(), "a stranger's bytes reached the canonical name"
        assert (staged / "theirs.md").read_text(encoding="utf-8") == "theirs"
        assert (aside / "agent.md").exists()

    def test_a_vanished_move_staging_is_reported_not_shrugged_off(
        self, two_projects, monkeypatch, caplog
    ):
        """The rollback must not read as clean, and the ``ENOENT`` is not the report.

        The same-fs stage consumed the source, so if the staging entry is gone
        by the time the promote runs, the artifact's only copy left this
        process's sight. Nothing can be moved and nothing can be deleted — the
        one thing the rollback owes is saying so, because a silent
        "nothing to do" is indistinguishable from a clean rollback in the log.
        Since #3619 it says so in the raised error too: a partial move, with the
        ``ENOENT`` as its cause, rather than the bare ``ENOENT``.
        """
        import logging as _logging
        import shutil as _shutil

        import memtomem.context.transfer as transfer_mod

        src_manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_dir = src_manifest.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_scan = transfer_mod.scan_artifact_tree

        def scan_then_vanish(*args, **kwargs):
            result = real_scan(*args, **kwargs)
            for staged in dst_root.glob(".migrate-*"):
                _shutil.rmtree(staged)
            return result

        monkeypatch.setattr(transfer_mod, "scan_artifact_tree", scan_then_vanish)
        caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

        with pytest.raises(MigratePartialError) as exc_info:
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="move",
                apply_=True,
            )

        cause = exc_info.value.__cause__
        assert isinstance(cause, OSError) and cause.errno == errno.ENOENT, cause
        assert not isinstance(cause, FileExistsError)
        assert "is no longer there" in str(exc_info.value)
        assert not src_dir.exists()
        # The ladder says so out loud. #2313 restated this arm and its
        # wording; what this cell pins is that the state is REPORTED at all —
        # a silent "nothing to do" here reads as a clean rollback while the
        # artifact is gone from both ends.
        # The ladder says so out loud. #2313 and #2327 both restated this arm
        # and its wording; what this cell pins is that the state is REPORTED —
        # a silent "nothing to do" reads as a clean rollback while the artifact
        # is gone from both ends. Since #2327 the report is a probe of what
        # actually survives, and here that set is empty. Since #3608 it says
        # so as an observation about the paths it checked, not as "nothing left
        # to recover", which no order of probes could keep true.
        assert any(
            "no transfer staging copy of them was found" in r.getMessage()
            and str(src_dir) in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

    def test_a_replaced_parked_source_is_not_recommended_for_deletion(
        self, two_projects, monkeypatch, caplog
    ):
        """A committed move whose parked copy was replaced must not say "remove it".

        On the EXDEV path the move commits at the promote and then drops the
        entry it parked the source in. If that entry has been replaced, the
        generic partial-move remediation — which names the path and tells the
        operator to remove it — is now pointing at somebody else's object. The
        identity error proves that, so it gets its own message: leave that
        entry alone, verify the destination, and go looking for the parked copy
        under whatever name it was renamed to (#2314 round 3).
        """
        import logging as _logging

        import memtomem.context.transfer as transfer_mod
        from memtomem.context import migrate as migrate_mod
        from memtomem.context.migrate import MigratePartialError

        src_manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_dir = src_manifest.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        # Cross-STORE renames only: parking the source and renaming it back
        # are same-parent by construction, and answering EXDEV to those would
        # make the copy fallback unreachable (the shape #2313's own cell uses).
        real_rename = migrate_mod.rename_no_replace

        def exdev_rename(src, dst, **kwargs):
            if Path(src).parent != Path(dst).parent:
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
            return real_rename(src, dst, **kwargs)

        monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", exdev_rename)
        replaced: list[Path] = []
        real_promote = transfer_mod._promote_move

        def promote_then_usurp(claim, dst):
            # The promote commits the move; the parked source is replaced
            # immediately afterwards, before the cleanup that removes it.
            real_promote(claim, dst)
            parked = [p for p in src_dir.parent.glob(".migrate-*") if p.is_dir()]
            assert len(parked) == 1, parked
            parked[0].rename(parked[0].with_name(parked[0].name + ".aside"))
            parked[0].mkdir()
            parked[0].chmod(0o700)
            (parked[0] / "theirs.md").write_text("theirs", encoding="utf-8")
            replaced.append(parked[0])

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_then_usurp)
        caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

        with pytest.raises(MigratePartialError) as exc_info:
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="move",
                apply_=True,
            )

        message = exc_info.value.message
        assert "do NOT" in message and "remove it" in message
        assert "Fan-out cleanup has not run." in message
        # The move itself committed, and the replacement is untouched.
        assert (dst_root / "foo" / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert (replaced[0] / "theirs.md").read_text(encoding="utf-8") == "theirs"

    def test_a_flat_rename_refuses_to_rewrite_a_replacement(self, two_projects, monkeypatch):
        """The rewrite reads, mutates and re-writes the staging entry itself.

        For a FLAT artifact the manifest IS staging, so a replaced entry would
        otherwise have ITS bytes read, its ``name:`` rewritten to our
        destination name, and the result written back — and, if ownership were
        refreshed by looking at the pathname afterwards, blessed as ours and
        promoted. The check therefore comes before the READ, and the identity
        after the write is the one ``atomic_write_bytes`` reports off its own
        descriptor.
        """
        import memtomem.context.transfer as transfer_mod
        from memtomem.context.migrate import StagingIdentityLostError

        src_root = _canonical_root(two_projects, "agents", "project_shared", "a")
        src_root.mkdir(parents=True)
        (src_root / "foo.md").write_text(_AGENT_BODY_CLEAN, encoding="utf-8")
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        seen: list[tuple[Path, Path]] = []
        original_stage = transfer_mod._stage_copy

        def stage_then_usurp(*args, **kwargs):
            claimed = original_stage(*args, **kwargs)
            # A flat artifact stages as a FILE, so the usurper leaves a file.
            seen.append(_usurp_staging(dst_root, shape="file"))
            return claimed

        monkeypatch.setattr(transfer_mod, "_stage_copy", stage_then_usurp)

        with pytest.raises(StagingIdentityLostError) as exc_info:
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="copy",
                apply_=True,
                new_name="bar",
            )

        # WHICH guard caught it is the point. The write-time guard would also
        # keep the bytes intact, so an outcome-only assertion here stays green
        # with this check deleted; naming the action pins that we refused
        # before reading a stranger's frontmatter at all.
        assert "Refused: read the staged manifest for a rename" in str(exc_info.value)
        staged, aside = seen[0]
        assert not (dst_root / "bar.md").exists()
        _assert_replacement_survived(staged)
        assert aside.exists(), "our own staging survived under its new name"

    def test_a_flat_rename_refuses_a_replacement_that_lands_mid_write(
        self, two_projects, monkeypatch
    ):
        """The check before the READ is a whole rewrite older than the replace.

        ``atomic_write_bytes`` writes a tempfile and then ``os.replace``s it
        onto the pathname — and that replace CONSUMES whatever is there. A
        usurper landing after the pre-read check would have its entry replaced
        by our bytes and its inode adopted as ours, so the write takes a fresh
        answer in the last instant before the rename (#2314 round 2). One
        syscall still separates that answer from the act; nothing portable
        closes it, and the docstring says so rather than implying otherwise.
        """
        from memtomem.context import _atomic as atomic_mod
        from memtomem.context.migrate import StagingIdentityLostError

        src_root = _canonical_root(two_projects, "agents", "project_shared", "a")
        src_root.mkdir(parents=True)
        (src_root / "foo.md").write_text(_AGENT_BODY_CLEAN, encoding="utf-8")
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_fsync = atomic_mod._fsync_fd
        seen: list[tuple[Path, Path]] = []

        def flush_then_usurp(fd, *args, **kwargs):
            # Our own flush seam, one statement before the writer's guard runs:
            # the tempfile is written and the destination is about to be
            # replaced. Hooking a stdlib primitive here instead would re-enter
            # whenever the helper below does its own I/O.
            result = real_fsync(fd, *args, **kwargs)
            if not seen and list(dst_root.glob(".migrate-*")):
                seen.append(_usurp_staging(dst_root, shape="file"))
            return result

        monkeypatch.setattr(atomic_mod, "_fsync_fd", flush_then_usurp)

        with pytest.raises(StagingIdentityLostError, match="was replaced out of band"):
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="copy",
                apply_=True,
                new_name="bar",
            )

        staged, aside = seen[0]
        assert not (dst_root / "bar.md").exists()
        _assert_replacement_survived(staged)
        # Our own entry is untouched too: the write aborted before the replace.
        assert aside.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    def test_a_flat_rename_still_cleans_up_its_own_staging(self, two_projects):
        """The anti-leak pin for the identity refresh (#2314).

        For a FLAT artifact the manifest IS the staging entry, and the ``--as``
        rewrite goes through ``atomic_write_bytes`` — ``mkstemp`` + ``os.replace``
        — so it legitimately swaps the inode the claim recorded. Without
        ``claim.adopt()`` taking the identity that write reports, the rollback
        would read our own rewrite as a stranger's entry and preserve it,
        leaking a full staging entry into
        the destination store on EVERY ordinary failure. ``.migrate-*`` is not
        reapable, so that leak is permanent and invisible to discovery.
        """
        src_root = _canonical_root(two_projects, "agents", "project_shared", "a")
        src_root.mkdir(parents=True)
        flat = src_root / "foo.md"
        flat.write_text(
            f"---\nname: foo\ndescription: d\n---\n\nkey={_SECRET_LITERAL}\n",
            encoding="utf-8",
        )
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")

        with pytest.raises(PrivacyBlockedError):
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="copy",
                apply_=True,
                new_name="bar",
            )

        assert not list(dst_root.glob(".migrate-*")), "the rewritten staging entry leaked"
        assert not (dst_root / "bar.md").exists()


_OCCUPANT_SHAPES = [
    "file",
    "empty_dir",
    pytest.param("dangling_symlink", marks=pytest.mark.requires_symlinks),
]


@pytest.mark.parametrize("mode", ["copy", "move"])
@pytest.mark.parametrize("shape", _OCCUPANT_SHAPES)
def test_promote_refuses_an_occupant_created_after_the_check(
    two_projects, monkeypatch, shape, mode
):
    """An entry appearing between the promote's check and its act is refused.

    Pre-#2312 the promote read ``dst.exists()`` and then called
    ``os.replace``, so an occupant created in between was silently
    replaced: a regular file overwritten, an empty directory replaced
    (POSIX ``rename`` does that), a dangling symlink unlinked. Now the
    kernel refuses, and the refusal is the typed collision the surfaces
    already declare rather than a bare ``OSError``.

    The pin bites on the primitive too: revert the promote to
    ``exists()`` + ``os.replace`` and the wrapper never fires, so nothing
    is planted, the promote succeeds and ``pytest.raises`` fails.
    """
    import memtomem.context.migrate as migrate_mod
    from memtomem.context.transfer import TransferCollisionError

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    calls: list[Path] = []
    monkeypatch.setattr(
        migrate_mod,
        "rename_no_replace",
        _plant_at_rename(migrate_mod, dst_dir, shape, calls),
    )

    with pytest.raises(TransferCollisionError, match="appeared during promote"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode=mode,
            apply_=True,
        )

    assert calls, "the promote must go through the no-replace rename primitive"
    # The occupant is untouched — this is the whole point.
    _assert_intact(dst_dir, shape)
    # Source recovered by the rollback; no staging residue at the destination.
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not list(dst_dir.parent.glob(".migrate-*"))


@pytest.mark.parametrize("shape", _OCCUPANT_SHAPES)
def test_rollback_refuses_an_occupied_src_and_keeps_staging(
    two_projects, monkeypatch, caplog, shape
):
    """An occupant at ``src_path`` refuses the rename-back; staging survives.

    The ladder's ``src_path.exists()`` branch already covers an occupant
    that is there when the check runs. This is the window AFTER it: the
    entry appears just before the rename-back. Pre-#2312 ``os.replace``
    replaced an empty directory there outright, destroying an entry we
    did not create while consuming the only copy of the source bytes.

    Staging is preserved on every refusal, and the ERROR says the source
    is occupied rather than advising ``mv`` onto somebody else's entry. The
    Gate A block is not the answer either (#3619): the source was not put back,
    so the move is partial, and the error names staging as this transfer's.
    """
    import logging as _logging

    from memtomem.context import migrate as migrate_mod

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    src_dir = src_manifest.parent
    secret_body = f"---\nname: foo\n---\n\napi_key={_SECRET_LITERAL}\n"
    _write_versions(src_dir, secret_body)

    calls: list[Path] = []
    # The rename-back lives in ``migrate._restore_source`` since #2313 — one
    # implementation shared by the rollback ladder and the stager's own
    # unwind — so the seam is migrate's binding, and the ERROR it logs
    # carries migrate's logger name.
    monkeypatch.setattr(
        migrate_mod,
        "rename_no_replace",
        _plant_at_rename(migrate_mod, src_dir, shape, calls),
    )
    caplog.set_level(_logging.ERROR, logger="memtomem.context.migrate")

    # Gate A blocks the shared landing, which is what sends us to rollback.
    with pytest.raises(MigratePartialError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    assert calls, "the rollback must go through the no-replace rename primitive"
    # The occupant survives, and so do the source bytes — in staging.
    _assert_intact(src_dir, shape)
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    surviving = list(dst_root.glob(".migrate-foo-*.tmp"))
    assert len(surviving) == 1, surviving
    assert (surviving[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not (dst_root / "foo").exists()
    assert isinstance(exc_info.value.__cause__, PrivacyBlockedError)
    assert f"{surviving[0]} is the entry this transfer created" in str(exc_info.value)

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "rename-back refused" in m and str(src_dir) in m and ".migrate-foo-" in m for m in messages
    ), messages
    # It must NOT tell the operator to mv onto an occupied path.
    assert not any("mv it back" in m for m in messages), messages


@pytest.mark.requires_symlinks
def test_rollback_restores_a_flat_canonical_whose_link_went_dangling(
    two_projects, monkeypatch, caplog
):
    """Staging that is a dangling symlink is still renamed back, not stranded.

    A flat canonical may be a symlink, and staging preserves it as one
    (``_stage_copy_into`` does not dereference). If its target disappears
    mid-transfer the staged entry is a dangling link, which
    ``staging.exists()`` reports as absent — the ladder then fell through
    to "nothing to do", leaving the link in the destination store with
    the source name empty. ``lexists`` sees it.

    Revert that one word to ``exists()`` and the final assertion fails:
    src stays gone and staging is stranded.
    """
    import logging as _logging

    import memtomem.context.transfer as transfer_mod

    target = two_projects["a"] / "outside" / "real-agent.md"
    target.parent.mkdir(parents=True)
    target.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")

    src_root = _canonical_root(two_projects, "agents", "project_shared", "a")
    src_root.mkdir(parents=True, exist_ok=True)
    flat = src_root / "foo.md"
    flat.symlink_to(target)

    real_scan = transfer_mod.scan_artifact_tree

    def scan_then_break_the_link(*args, **kwargs):
        # After staging has consumed the source link, delete its target so
        # the staged entry becomes dangling, then fail the landing so the
        # rollback has to put that dangling link back. Any exception does —
        # the ladder lives in an ``except BaseException``.
        real_scan(*args, **kwargs)
        if target.exists():
            target.unlink()
        raise RuntimeError("forced failure after the link went dangling")

    monkeypatch.setattr(transfer_mod, "scan_artifact_tree", scan_then_break_the_link)
    caplog.set_level(_logging.ERROR, logger="memtomem.context.transfer")

    with pytest.raises(RuntimeError, match="forced failure"):
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    # The link is back where it came from, still a link, still dangling.
    assert flat.is_symlink(), "the dangling staged link was not renamed back"
    assert not flat.exists()
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert not list(dst_root.glob(".migrate-*")), "staging was stranded at the destination"


def test_exdev_fallback_cross_project_move(two_projects, monkeypatch):
    """EXDEV on the staging rename falls back to copy; move still completes."""
    from memtomem.context import migrate as migrate_mod

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    real_rename = migrate_mod.rename_no_replace

    def exdev_rename(src, dst, **kwargs):
        # Cross-STORE only. Staging into the destination store is the one
        # rename that changes parents; parking the source in a holding entry
        # beside itself and renaming it back are same-parent by construction
        # (#2313), and answering EXDEV to those would make the copy fallback
        # unreachable.
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real_rename(src, dst, **kwargs)

    # _stage_move stages with the no-replace rename it imported by name
    # (#2309), so patch that binding in the migrate module namespace.
    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", exdev_rename)

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
        apply_=True,
    )

    assert result.transferred is True
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "foo" / "agent.md"
    )
    assert dst_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # EXDEV cleanup removed the stale source copy.
    assert not src_manifest.parent.exists()


@pytest.mark.parametrize("fail_at", ["fill", "promote"])
@pytest.mark.parametrize("shape", ["dir", "flat"])
def test_exdev_unrestored_move_names_the_artifact_destination(
    two_projects, monkeypatch, shape, fail_at
):
    """#3906: a failed fill and a failed promote report the same partial move.

    Both leave the source parked with the rename-back refused. A failed fill is
    reported by ``_stage_move``'s own unwind, a failed promote by the transfer
    rollback ladder; each report must name the artifact as ``kind/name`` and
    carry the artifact's destination, not the destination store.
    """
    from memtomem.context import migrate as migrate_mod
    from memtomem.context import transfer as transfer_mod

    leaf = "foo" if shape == "dir" else "foo.md"
    if shape == "dir":
        src = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        ).parent
    else:
        src_store = _canonical_root(two_projects, "agents", "project_shared", "a")
        src_store.mkdir(parents=True)
        src = src_store / leaf
        src.write_text(_AGENT_BODY_CLEAN, encoding="utf-8")
    dst = _canonical_root(two_projects, "agents", "project_shared", "b") / leaf
    injected = OSError(errno.EIO, f"injected {fail_at} failure")
    real_rename = migrate_mod.rename_no_replace

    def rename(a, b, **kwargs):
        if Path(a).parent != Path(b).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(a))
        if Path(b) == src:
            raise OSError(errno.EIO, "injected rename-back failure", str(a))
        return real_rename(a, b, **kwargs)

    def fail(*args, **kwargs):
        raise injected

    monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
    if fail_at == "fill":
        monkeypatch.setattr(migrate_mod, "_stage_copy_into", fail)
    else:
        monkeypatch.setattr(transfer_mod, "_promote_move", fail)

    with pytest.raises(MigratePartialError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    assert exc_info.value.__cause__ is injected
    assert exc_info.value.src_path == src
    assert exc_info.value.dst_path == dst
    assert exc_info.value.message.startswith("transfer of agents/foo did not complete")


def test_exdev_src_cleanup_failure_cross_root_partial_error(two_projects, monkeypatch):
    """Cross-root partial move raises with root-qualified remediation wording."""
    from memtomem.context import migrate as migrate_mod

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    src_dir = src_manifest.parent
    real_rename = migrate_mod.rename_no_replace
    real_rmtree = shutil.rmtree

    def exdev_rename(src, dst, **kwargs):
        # Cross-STORE only. Staging into the destination store is the one
        # rename that changes parents; parking the source in a holding entry
        # beside itself and renaming it back are same-parent by construction
        # (#2313), and answering EXDEV to those would make the copy fallback
        # unreachable.
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real_rename(src, dst, **kwargs)

    def failing_rmtree(path, *args, **kwargs):
        # The post-promote removal targets the HOLDING entry the source was
        # parked in, not the canonical path — that path is left alone on
        # purpose now (#2313).
        if Path(path).parent == src_dir.parent and Path(path).name.startswith(".migrate-foo-"):
            raise OSError(13, "Permission denied", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", exdev_rename)
    monkeypatch.setattr("memtomem.context.transfer.shutil.rmtree", failing_rmtree)

    with pytest.raises(MigratePartialError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    message = exc_info.value.message
    assert message.startswith("Transfer agents/foo:")
    assert "in the source project" in message
    expected_cmd = (
        f"cd {shlex.quote(str(two_projects['b']))} "
        "&& mm context sync --include=agents --scope project_shared"
    )
    assert expected_cmd in message
    # What survives on the source side is the HOLDING entry, not a second
    # canonical: the canonical path was renamed away before the copy and is
    # never removed by name, so anything a racing writer put back there would
    # be theirs (#2313).
    assert not src_manifest.is_file()
    assert not src_dir.exists()
    leftovers = list(src_dir.parent.glob(".migrate-foo-*.tmp"))
    assert len(leftovers) == 1, leftovers
    assert (leftovers[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # The remediation names that entry — the operator cannot act on a path
    # the message does not print.
    assert str(leftovers[0]) in message
    assert exc_info.value.src_path == leftovers[0]
    # ...and it no longer claims two canonicals, which stopped being true.
    assert "Both canonicals" not in message
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "foo" / "agent.md"
    )
    assert dst_manifest.is_file()


# ── skills (dir tree with extra assets) ──────────────────────────────


def test_move_skill_cross_project_with_assets(two_projects):
    """Skill dir trees (manifest + extra assets) move whole across projects."""
    manifest = _write_canonical(
        two_projects, "skills", "project_shared", "a", "foo", _SKILL_BODY_CLEAN
    )
    helper = manifest.parent / "scripts" / "run.sh"
    helper.parent.mkdir(parents=True)
    helper.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

    result = transfer_artifact(
        "skills",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
        apply_=True,
    )

    assert result.transferred is True
    dst_dir = _canonical_root(two_projects, "skills", "project_shared", "b") / "foo"
    assert (dst_dir / "SKILL.md").read_text(encoding="utf-8") == _SKILL_BODY_CLEAN
    assert (dst_dir / "scripts" / "run.sh").is_file()
    assert not manifest.parent.exists()


def test_copy_into_user_tier_sync_command(two_projects):
    """User-tier destination: sync command is project-independent (no cd prefix)."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=None,
        to_scope="user",
        mode="copy",
        apply_=True,
    )

    assert result.needs_sync is True
    assert result.sync_command == "mm context sync --include=agents --scope user"
    dst_manifest = _canonical_root(two_projects, "agents", "user", "a") / "foo" / "agent.md"
    assert dst_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN


# ── install-provenance carry-over (A-4 #1275) ────────────────────────

_FULL_PIN = "deadbeef" * 5  # 40-char lowercase hex — the ADR-0008 stored-pin shape
_OTHER_PIN = "cafebabe" * 5


def _wiki_install_entry(root: Path, kind: str, name: str, *, pin: str = _FULL_PIN) -> None:
    """Write a wiki-install-shaped lock.json entry over the on-disk tree.

    Mirrors what install/update write (#1247 id 15): per-file SHA-256
    digests hashed from the canonical bytes, ``files`` == digest keys,
    ``installed_at`` captured from the dest tree so the
    ``digests_installed_at`` pairing validates and ``is_asset_dirty``
    takes the digest branch.
    """
    dest = root / ".memtomem" / kind / name
    digests = {
        f.relative_to(dest).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in iter_installed_files(dest)
    }
    Lockfile.at(root).upsert_entry(
        kind,
        name,
        wiki_commit=pin,
        installed_at=installed_at_from_dest(dest),
        files=sorted(digests),
        files_commit=pin,
        digests=digests,
    )


def _shared_to_shared(mode: str, two_projects, *, apply_: bool = True, new_name: str | None = None):
    return transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode=mode,
        apply_=apply_,
        new_name=new_name,
    )


def test_provenance_carried_on_clean_move(two_projects):
    """Clean wiki install, shared→shared move: entry lands at B, leaves A.

    The destination entry must be status-serviceable: carried pin, valid
    digest pairing (``digests_from_entry`` non-None), and a clean
    ``is_asset_dirty`` classification — the inputs that make ``mm context
    status`` render ok/behind instead of untracked. ``versions/`` travels
    inside the artifact dir and is part of the digest surface.
    """
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    _write_versions(src_manifest.parent, _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo")
    src_entry = Lockfile.at(two_projects["a"]).read_entry("agents", "foo")
    assert src_entry is not None

    result = _shared_to_shared("move", two_projects)

    assert result.transferred is True
    assert result.provenance == "carried"
    assert result.provenance_reason is None and result.provenance_reason_code is None
    dst_entry = Lockfile.at(two_projects["b"]).read_entry("agents", "foo")
    assert dst_entry is not None
    assert dst_entry["wiki_commit"] == _FULL_PIN
    assert dst_entry["files"] == src_entry["files"]
    assert dst_entry["digests"] == src_entry["digests"]
    # Paired keys recomputed from the promoted tree, and the pairing
    # validates there (digest branch active at the destination).
    assert digests_from_entry(dst_entry) is not None
    assert is_asset_dirty(two_projects["b"], "agents", "foo").reason == "clean"
    # Source entry removed AFTER the destination carry (move semantics).
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is None


def test_provenance_carried_on_clean_copy_keeps_source_entry(two_projects):
    """Clean wiki install, shared→shared copy: entries at BOTH ends, source verbatim."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo")
    src_entry_before = Lockfile.at(two_projects["a"]).read_entry("agents", "foo")

    result = _shared_to_shared("copy", two_projects)

    assert result.provenance == "carried"
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") == src_entry_before
    dst_entry = Lockfile.at(two_projects["b"]).read_entry("agents", "foo")
    assert dst_entry is not None and dst_entry["wiki_commit"] == _FULL_PIN
    assert is_asset_dirty(two_projects["b"], "agents", "foo").reason == "clean"


def test_provenance_dirty_source_move_lands_untracked(two_projects):
    """Dirty source: bytes still move, no destination entry, source entry dropped."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    _wiki_install_entry(two_projects["a"], "agents", "foo")
    src_manifest.write_text(_AGENT_BODY_CLEAN + "\nlocal edit\n", encoding="utf-8")

    result = _shared_to_shared("move", two_projects)

    assert result.transferred is True  # dirty blocks the carry, not the move
    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "source_dirty"
    assert "local edits" in result.provenance_reason
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    assert (dst_dir / "agent.md").read_text(encoding="utf-8").endswith("local edit\n")
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None
    # Move still drops the (now-dangling) source entry — #1123 B4-1.
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is None


def test_provenance_dirty_source_copy_keeps_source_entry(two_projects):
    """Dirty source on copy: no destination entry, source entry untouched."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    _wiki_install_entry(two_projects["a"], "agents", "foo")
    (src_manifest.parent / "extra.md").write_text("unrecorded addition\n", encoding="utf-8")

    result = _shared_to_shared("copy", two_projects)

    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "source_dirty"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is not None


def test_provenance_not_applicable_without_entry_and_other_tier_pairs(two_projects):
    """No lock.json entry → quiet not_applicable; non-shared→shared pairs likewise."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)

    result = _shared_to_shared("copy", two_projects)
    assert result.provenance == "not_applicable"
    assert result.provenance_reason is None and result.provenance_reason_code is None

    # shared→project_local with a CLEAN wiki entry: the lockfile only
    # tracks project_shared installs, so the pair stays not_applicable
    # (and the move-out entry drop keeps today's behavior).
    _write_canonical(two_projects, "commands", "project_shared", "a", "bar", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "commands", "bar")
    result = transfer_artifact(
        "commands",
        "bar",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_local",
        mode="move",
        apply_=True,
    )
    assert result.provenance == "not_applicable"
    assert Lockfile.at(two_projects["a"]).read_entry("commands", "bar") is None


def test_provenance_legacy_entry_without_digests_not_carried(two_projects):
    """Pre-digest entry (mtime evidence only) must not carry — no minting digests."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    Lockfile.at(two_projects["a"]).upsert_entry(
        "agents",
        "foo",
        wiki_commit=_FULL_PIN,
        installed_at=installed_at_from_dest(src_manifest.parent),
    )

    result = _shared_to_shared("copy", two_projects)

    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "source_no_digests"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None


def test_provenance_abbreviated_pin_not_carried(two_projects):
    """A non-40-hex wiki_commit violates the ADR-0008 stored-pin contract."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo", pin="abc123")

    result = _shared_to_shared("copy", two_projects)

    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "source_invalid_pin"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None


def test_provenance_renamed_copy_not_carried(two_projects):
    """--as rename: entries are keyed by wiki asset name; carrying would mistarget update."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo")

    result = _shared_to_shared("copy", two_projects, new_name="bar")

    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "renamed_copy"
    dst_lock = Lockfile.at(two_projects["b"])
    assert dst_lock.read_entry("agents", "bar") is None
    assert dst_lock.read_entry("agents", "foo") is None


def test_provenance_corrupt_dest_lockfile_warns_but_move_commits(two_projects, caplog):
    """Corrupt destination lock.json: loud warning, no un-commit, garbage preserved."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo")
    dst_lock_path = two_projects["b"] / ".memtomem" / "lock.json"
    dst_lock_path.parent.mkdir(parents=True, exist_ok=True)
    dst_lock_path.write_bytes(b"{not json")

    with caplog.at_level("WARNING", logger="memtomem.context.transfer"):
        result = _shared_to_shared("move", two_projects)

    assert result.transferred is True
    dst_manifest = (
        _canonical_root(two_projects, "agents", "project_shared", "b") / "foo" / "agent.md"
    )
    assert dst_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "dest_lockfile_error"
    assert any("destination lock.json" in r.message for r in caplog.records)
    # The corrupt file is preserved for the user to fix — never reset
    # (#1247 id 16: a tolerant reset would be persisted).
    assert dst_lock_path.read_bytes() == b"{not json"


def test_provenance_corrupt_source_lockfile_not_carried(two_projects, caplog):
    """Corrupt SOURCE lock.json: transfer proceeds, provenance skip says why."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    src_lock_path = two_projects["a"] / ".memtomem" / "lock.json"
    src_lock_path.parent.mkdir(parents=True, exist_ok=True)
    src_lock_path.write_bytes(b"\x00garbage")

    with caplog.at_level("WARNING", logger="memtomem.context.transfer"):
        result = _shared_to_shared("move", two_projects)

    assert result.transferred is True
    assert result.provenance == "not_carried"
    assert result.provenance_reason_code == "source_lockfile_unreadable"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None


def test_provenance_dry_run_previews_without_writing(two_projects):
    """Dry-run reports the carry plan and mutates neither lockfile."""
    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _wiki_install_entry(two_projects["a"], "agents", "foo")

    preview = _shared_to_shared("move", two_projects, apply_=False)

    assert preview.transferred is False
    assert preview.provenance == "carried"  # planned; apply re-verifies
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None
    assert Lockfile.at(two_projects["a"]).read_entry("agents", "foo") is not None

    applied = _shared_to_shared("move", two_projects)
    assert applied.provenance == "carried"  # dry-run/apply parity on the clean path


def test_carry_provenance_digest_mismatch_refuses(two_projects):
    """The post-promote equality gate: foreign bytes at dst → no entry written.

    Unit-level pin of the TOCTOU close — a plan whose digest map does not
    match the on-disk destination tree (as if the bytes changed between
    classification and promote) must refuse rather than bless.
    """
    _write_canonical(two_projects, "agents", "project_shared", "b", "foo", _AGENT_BODY_CLEAN)
    dst_path = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    plan = _ProvenancePlan(carry=True, wiki_commit=_FULL_PIN, digests={"agent.md": "0" * 64})

    outcome = _carry_provenance("agents", "foo", dst_path, two_projects["b"], plan)

    assert outcome[0] == "not_carried"
    assert outcome[2] == "dest_bytes_unverified"
    assert Lockfile.at(two_projects["b"]).read_entry("agents", "foo") is None


# ── lock_timeout budget (A-5 #1276) ──────────────────────────────────


def test_lock_timeout_self_aborts_with_nothing_committed(two_projects):
    """A held destination sidecar lock + bounded budget → TimeoutError,
    zero filesystem change (the web route's orphan-thread guard, #1145
    shape). portalocker contends across separate fds in-process, so the
    held lock below blocks the engine exactly like a foreign process."""
    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    dst_dir = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"
    dst_lock = _lock_path_for(dst_dir)

    with _file_lock(dst_lock):
        with pytest.raises(TimeoutError, match="held by another process"):
            transfer_artifact(
                "agents",
                "foo",
                src_project_root=two_projects["a"],
                from_scope="project_shared",
                dst_project_root=two_projects["b"],
                to_scope="project_shared",
                mode="move",
                apply_=True,
                lock_timeout=0.2,
            )

    # Nothing acquired → nothing staged or committed; source untouched.
    assert src_manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not dst_dir.exists()
    assert not list(dst_dir.parent.glob(".migrate-*"))


def test_lock_timeout_budget_shared_across_pair(two_projects, monkeypatch):
    """The budget is a whole-call deadline: the second acquisition gets the
    remainder, not a fresh allowance (worst case N, not 2N)."""
    import contextlib as _ctx
    import time as _time

    import memtomem.context._canonical_txn as txn_mod

    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    seen: list[float | None] = []
    real = _file_lock

    @_ctx.contextmanager
    def slow_lock(lock_path: Path, *, timeout: float | None = None):
        seen.append(timeout)
        _time.sleep(0.1)  # consume budget while "acquiring"
        with real(lock_path, timeout=timeout):
            yield

    monkeypatch.setattr(txn_mod, "_file_lock", slow_lock)

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
        lock_timeout=5.0,
    )

    assert len(seen) == 2
    assert all(t is not None for t in seen)
    assert seen[0] <= 5.0 + BUDGET_TOLERANCE_S
    # The 0.1s spent inside the first acquisition must come off the
    # second's allowance.
    assert seen[1] <= seen[0] - 0.05


def test_lock_timeout_default_none_passes_unbounded(two_projects, monkeypatch):
    """Default ``lock_timeout=None`` keeps the historical blocking waits —
    every CLI/MCP call site is byte-for-byte unaffected."""
    import memtomem.context._canonical_txn as txn_mod

    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    seen: list[float | None] = []
    real = _file_lock

    def logging_lock(lock_path: Path, *, timeout: float | None = None):
        seen.append(timeout)
        return real(lock_path, timeout=timeout)

    monkeypatch.setattr(txn_mod, "_file_lock", logging_lock)

    transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="copy",
        apply_=True,
    )

    assert seen == [None, None]


# ── typed engine exceptions (A-5 #1276) ──────────────────────────────


def test_source_not_found_is_typed_with_pinned_literal(two_projects):
    """``ArtifactNotFoundError`` is a ClickException subclass with the
    byte-identical historical message — CLI/MCP/migrate consumers see no
    change; the web route maps the TYPE to 404. Full-equality pin, not a
    substring search (Codex review: an unanchored match would let most of
    the literal drift)."""
    from memtomem.context.migrate import ArtifactNotFoundError

    with pytest.raises(ArtifactNotFoundError) as excinfo:
        transfer_artifact(
            "agents",
            "ghost",
            src_project_root=two_projects["a"],
            from_scope=None,
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=False,
        )
    assert isinstance(excinfo.value, click.ClickException)
    assert excinfo.value.message == (
        "agents/ghost not found in any scope (user / project_shared / project_local)."
    )


def test_collision_is_typed_with_pinned_literal(two_projects):
    """``TransferCollisionError`` carries the historical Row-15 wording —
    pinned by full equality including the remediation sentences."""
    from memtomem.context.transfer import TransferCollisionError

    _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
    _write_canonical(two_projects, "agents", "project_shared", "b", "foo", _AGENT_BODY_CLEAN)
    dst_path = _canonical_root(two_projects, "agents", "project_shared", "b") / "foo"

    with pytest.raises(TransferCollisionError) as excinfo:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=False,
        )
    assert isinstance(excinfo.value, click.ClickException)
    assert excinfo.value.message == (
        f"destination already exists: {dst_path}. "
        "Resolve manually or remove the existing entry first. "
        "--force does not overwrite scope-tier targets in PR-E4 "
        "(replace verb is a follow-up)."
    )


# ── #2313: the EXDEV copy reads a source only we can name ────────────


def test_exdev_writer_at_the_source_path_survives_cross_project(two_projects, monkeypatch):
    """The cross-project surface keeps a racing writer's bytes too.

    The scope-migrate suite pins both layouts and both edges of the copy;
    what this cell adds is the two-root path — a different source store, a
    different destination store, and the fan-out cleanup that runs after the
    locks release — because the holding entry lives in the SOURCE store and
    only this shape has one that is not also the destination.

    Mutation: restore the old ``shutil.rmtree(src_path)`` cleanup and the
    writer's bytes are gone.
    """
    from memtomem.context import migrate as migrate_mod

    src_manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    src_dir = src_manifest.parent
    real_rename = migrate_mod.rename_no_replace

    def exdev_rename(src, dst, **kwargs):
        if Path(src).parent != Path(dst).parent:
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
        return real_rename(src, dst, **kwargs)

    racer_body = "---\nname: foo\ndescription: racer\n---\n\nracer bytes\n"
    real_copytree = shutil.copytree
    fired: list[int] = []

    def copytree_then_race(*args, **kwargs):
        result = real_copytree(*args, **kwargs)
        # The writer lands after the bytes are read and before the promote —
        # the window the issue names. It finds the canonical path free,
        # because the source was parked before the copy began.
        fired.append(1)
        assert not src_dir.exists(), "the copy must not read the canonical path"
        src_dir.mkdir(parents=True)
        (src_dir / "agent.md").write_text(racer_body, encoding="utf-8")
        return result

    monkeypatch.setattr("memtomem.context.migrate.rename_no_replace", exdev_rename)
    monkeypatch.setattr(shutil, "copytree", copytree_then_race)

    result = transfer_artifact(
        "agents",
        "foo",
        src_project_root=two_projects["a"],
        from_scope="project_shared",
        dst_project_root=two_projects["b"],
        to_scope="project_shared",
        mode="move",
        apply_=True,
    )

    assert result.transferred is True
    assert fired, "the cell must have taken the EXDEV copy fallback"
    dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
    assert (dst_root / "foo" / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    # The racer keeps what it wrote, and neither store carries a leftover.
    assert (src_dir / "agent.md").read_text(encoding="utf-8") == racer_body
    assert not list(src_dir.parent.glob(".migrate-foo-*.tmp"))
    assert not list(dst_root.glob(".migrate-foo-*.tmp"))


class TestAMoveWithoutFileIdentity:
    """#3545: a move on a filesystem that reports no file identity.

    It used to consume the source, refuse to promote the entry it could not
    vouch for, and then report that entry as "replaced out of band" in a
    partial-commit error. Now the move refuses before it renames anything.
    """

    @staticmethod
    def _zero_every_inode(monkeypatch) -> None:
        real_lstat = Path.lstat

        class _Zeroed:
            def __init__(self, info):
                self._info = info

            def __getattr__(self, name):
                return getattr(self._info, name)

            st_ino = 0

        monkeypatch.setattr(Path, "lstat", lambda self, *a, **k: _Zeroed(real_lstat(self, *a, **k)))

    @staticmethod
    def _move(two_projects):
        return transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    def test_the_move_is_refused_before_the_source_is_consumed(self, two_projects, monkeypatch):
        from memtomem.context.migrate import StagingIdentityLostError

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_root = manifest.parent.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        self._zero_every_inode(monkeypatch)

        with pytest.raises(StagingIdentityLostError, match="does not report file identity"):
            self._move(two_projects)

        assert manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert not list(src_root.glob(".migrate-*"))
        assert not (dst_root / "foo").exists()
        assert not dst_root.exists() or not list(dst_root.glob(".migrate-*"))

    def test_an_unverifiable_staging_entry_is_not_called_replaced(self, two_projects, monkeypatch):
        """The anomaly path: the source reads fine, the staging capture does not.

        The rollback still cannot vouch for the entry holding the bytes, so the
        transfer is a partial commit — but nothing replaced that entry, and the
        bytes are at the path the message names.
        """
        import memtomem.context.migrate as migrate_mod

        _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_identity = migrate_mod._staging_identity

        def identity(path):
            if path.parent == dst_root and path.name.startswith(".migrate-"):
                return None
            return real_identity(path)

        monkeypatch.setattr(migrate_mod, "_staging_identity", identity)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        assert "replaced out of band" not in message
        assert "could not be verified" in message
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1
        assert str(staged[0]) in message
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN


class TestRollbackIdentityGaps:
    """#3608: the move rollback reports what a probe of each entry actually showed.

    ``os.path.lexists`` answers ``False`` for an entry it cannot read, and a
    re-read identity that fails looked the same as a replacement, so the
    recovery text said "gone", "no copy survives" or "replaced" about entries
    that were present, ours, and holding the artifact.
    """

    @staticmethod
    def _move(two_projects):
        return transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    @staticmethod
    def _exdev(monkeypatch) -> None:
        from memtomem.context import migrate as migrate_mod

        real_rename = migrate_mod.rename_no_replace

        def exdev_rename(src, dst, **kwargs):
            if Path(src).parent != Path(dst).parent:
                raise OSError(errno.EXDEV, "Invalid cross-device link", str(src))
            return real_rename(src, dst, **kwargs)

        monkeypatch.setattr(migrate_mod, "rename_no_replace", exdev_rename)

    def test_an_unreadable_staging_entry_is_not_reported_gone(
        self, two_projects, monkeypatch, caplog
    ):
        import logging as _logging

        import memtomem.context.transfer as transfer_mod
        from helpers import LstatFaults

        _write_canonical(two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN)
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        faults = LstatFaults(monkeypatch)

        def promote_fails(claim, dst):
            faults.denied.add(claim.path)
            raise OSError(errno.EIO, "injected promote failure")

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_fails)
        caplog.set_level(_logging.ERROR)

        # The source was consumed and could not be put back, and the entry
        # holding it cannot be vouched for: a partial commit that names the
        # entry as the place to look.
        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.denied.clear()
        messages = [r.getMessage() for r in caplog.records]
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert not any("no copy of them survives" in m for m in messages), messages
        assert not any("is gone" in m for m in messages), messages
        assert "could not be verified" in str(exc_info.value)
        assert str(staged[0]) in str(exc_info.value)
        assert any("could not be verified" in m and str(staged[0]) in m for m in messages)

    def test_an_unreadable_source_is_not_renamed_onto(self, two_projects, monkeypatch, caplog):
        """A source path the ladder cannot read may be occupied; nothing is put there.

        And the move is reported partial (#3619): staging still holds the bytes,
        so the injected failure is the cause, not the answer.
        """
        import logging as _logging

        import memtomem.context.transfer as transfer_mod
        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_dir = manifest.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        faults = LstatFaults(monkeypatch)

        def promote_fails(claim, dst):
            faults.denied.add(src_dir)
            raise OSError(errno.EIO, "injected promote failure")

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_fails)
        caplog.set_level(_logging.ERROR)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.denied.clear()
        messages = [r.getMessage() for r in caplog.records]
        assert not src_dir.exists()
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert any("could not be checked" in m and str(src_dir) in m for m in messages)
        assert "injected promote failure" in str(exc_info.value.__cause__)
        assert f"{staged[0]} is the entry this transfer created" in str(exc_info.value)

    def test_a_recreated_source_with_unverifiable_staging_is_a_partial_commit(
        self, two_projects, monkeypatch
    ):
        """Item 2: the refusal's "then retry" would move the racer's entry next time."""
        import memtomem.context.migrate as migrate_mod
        import memtomem.context.transfer as transfer_mod

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_identity = migrate_mod._staging_identity
        real_scan = transfer_mod.scan_artifact_tree

        def identity(path):
            if path.parent == dst_root and path.name.startswith(".migrate-"):
                return None
            return real_identity(path)

        def scan_and_recreate(*args, **kwargs):
            manifest.parent.mkdir(parents=True, exist_ok=True)
            manifest.write_text("racer\n", encoding="utf-8")
            return real_scan(*args, **kwargs)

        monkeypatch.setattr(migrate_mod, "_staging_identity", identity)
        monkeypatch.setattr(transfer_mod, "scan_artifact_tree", scan_and_recreate)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        assert "Do NOT retry" in message
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert str(staged[0]) in message
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert manifest.read_text(encoding="utf-8") == "racer\n"

    def test_exdev_cleanup_of_an_unverifiable_holding_entry_is_not_called_replaced(
        self, two_projects, monkeypatch
    ):
        import memtomem.context.transfer as transfer_mod
        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        self._exdev(monkeypatch)
        faults = LstatFaults(monkeypatch)
        real_promote = transfer_mod._promote_move

        def promote_then_zero(claim, dst):
            real_promote(claim, dst)
            faults.zeroed.update(src_store.glob(".migrate-*"))

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_then_zero)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.zeroed.clear()
        message = str(exc_info.value)
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert "is no longer the one this transfer parked" not in message
        assert "under a name it was renamed to" not in message
        assert "could not be verified" in message
        assert str(parked[0]) in message
        assert (parked[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    def test_exdev_cleanup_does_not_remove_an_unreadable_holding_entry(
        self, two_projects, monkeypatch
    ):
        """An entry the cleanup cannot verify is refused before anything is removed."""
        import memtomem.context.transfer as transfer_mod
        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        self._exdev(monkeypatch)
        faults = LstatFaults(monkeypatch)
        real_promote = transfer_mod._promote_move

        def promote_then_deny(claim, dst):
            real_promote(claim, dst)
            faults.denied.update(src_store.glob(".migrate-*"))

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_then_deny)

        with pytest.raises(MigratePartialError, match="could not be verified"):
            self._move(two_projects)

        faults.denied.clear()
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert (parked[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN


def test_a_removal_that_stops_on_an_unreadable_entry_is_not_reported_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3608: an ENOENT mid-removal is accepted only when the entry is SEEN absent.

    ``os.path.lexists`` calls an unreadable entry absent, so a removal that
    stopped half-way on an entry it could no longer read was reported as a
    completed one — and the move as finished, with the parked copy on disk.
    Since #3619 the check after the failure is the claim's own, for every
    errno, and its state travels to the caller with the original error.
    """
    from helpers import LstatFaults

    import memtomem.context.transfer as transfer_mod
    from memtomem.context.migrate import ClaimState, StagingClaim

    entry = tmp_path / ".migrate-foo-1-aa.tmp"
    entry.mkdir()
    (entry / "agent.md").write_text("parked\n", encoding="utf-8")
    claim = StagingClaim.capture(entry)
    faults = LstatFaults(monkeypatch)

    def rmtree_stops(path, *args, **kwargs):
        faults.denied.add(entry)
        raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(path))

    monkeypatch.setattr(transfer_mod.shutil, "rmtree", rmtree_stops)

    with pytest.raises(transfer_mod._RemovalStopped) as exc_info:
        transfer_mod._remove_entry(claim)

    faults.denied.clear()
    assert exc_info.value.state is ClaimState.UNVERIFIABLE
    assert isinstance(exc_info.value.error, FileNotFoundError)
    assert (entry / "agent.md").read_text(encoding="utf-8") == "parked\n"


def test_an_empty_staging_set_with_an_occupied_source_is_not_called_unrecoverable(
    two_projects, monkeypatch, caplog
):
    """#3608: "nothing left to recover" only when the canonical path was seen empty too.

    Here the bytes went home by hand: a writer renamed the staging entry back
    onto the source while the transfer was failing. No staging copy survives,
    and the artifact is exactly where the user left it.
    """
    import logging as _logging

    import memtomem.context.transfer as transfer_mod

    manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    src_dir = manifest.parent

    def promote_fails_after_a_hand_restore(claim, dst):
        claim.path.rename(src_dir)
        raise OSError(errno.EIO, "injected promote failure")

    monkeypatch.setattr(transfer_mod, "_promote_move", promote_fails_after_a_hand_restore)
    caplog.set_level(_logging.ERROR)

    with pytest.raises(MigratePartialError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    messages = [r.getMessage() for r in caplog.records]
    assert manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not any("nothing left to recover" in m for m in messages), messages
    assert any("no transfer staging copy of them was found" in m for m in messages), messages
    # The logs speak for this transfer only: the artifact is home here.
    assert not any("pre-move bytes were not put back" in m for m in messages), messages
    # Partial, because nothing this transfer saw shows the source home (#3619);
    # but worded so it stays true when, as here, the artifact IS home: the
    # restore is unconfirmed, not denied.
    message = str(exc_info.value)
    assert "could not confirm that the source was restored" in message
    assert "was not put back" not in message
    assert "may or may not be the artifact" in message


def test_a_source_restored_by_hand_during_the_rename_back_is_not_called_unrecoverable(
    two_projects, monkeypatch, caplog
):
    """#3608: a summary that finds no staging copy does not call the bytes gone.

    The source was seen absent before the rename-back, then a writer put the
    staging entry back by hand while that rename was failing. Judged by that
    earlier probe, the summary said "nothing left to recover" with the
    artifact at its canonical path. It now states only what it checked — no
    staging copy found, the canonical path unchecked — so no ordering of the
    writer against its probes can make it claim the bytes are gone.
    """
    import logging as _logging

    import memtomem.context.migrate as migrate_mod
    import memtomem.context.transfer as transfer_mod

    manifest = _write_canonical(
        two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
    )
    src_dir = manifest.parent
    real_rename = migrate_mod.rename_no_replace

    def rename(a, b, **kwargs):
        if Path(b) == src_dir:
            # The rename-back: a writer restores the entry by hand first.
            Path(a).rename(src_dir)
            raise OSError(errno.EIO, "injected rename-back failure", str(a))
        return real_rename(a, b, **kwargs)

    def promote_fails(claim, dst):
        raise OSError(errno.EIO, "injected promote failure")

    monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)
    monkeypatch.setattr(transfer_mod, "_promote_move", promote_fails)
    caplog.set_level(_logging.ERROR)

    with pytest.raises(MigratePartialError) as exc_info:
        transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    messages = [r.getMessage() for r in caplog.records]
    assert manifest.read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
    assert not any("nothing left to recover" in m for m in messages), messages
    assert any("no transfer staging copy of them was found" in m for m in messages), messages
    # The logs speak for this transfer only: the artifact is home here.
    assert not any("pre-move bytes were not put back" in m for m in messages), messages
    # Partial, because nothing this transfer saw shows the source home (#3619);
    # but worded so it stays true when, as here, the artifact IS home: the
    # restore is unconfirmed, not denied.
    message = str(exc_info.value)
    assert "could not confirm that the source was restored" in message
    assert "was not put back" not in message
    assert "may or may not be the artifact" in message


class TestPostFailureObservation:
    """#3619: a failed step reports what a probe shows after it, not before it.

    #3608 made the rollback judge each entry from one ``lstat`` and act only on
    an entry shown to be ours. What it left is the same shape one step later:
    a removal or rename-back that FAILS, and a report worded from what was true
    before the failure — removal advice for an entry that is no longer ours, a
    retry-shaped collision while the artifact is parked, a staging copy left
    unnamed.
    """

    @staticmethod
    def _move(two_projects):
        return transfer_artifact(
            "agents",
            "foo",
            src_project_root=two_projects["a"],
            from_scope="project_shared",
            dst_project_root=two_projects["b"],
            to_scope="project_shared",
            mode="move",
            apply_=True,
        )

    @staticmethod
    def _holding_rmtree(monkeypatch, src_store: Path, after_first_child) -> None:
        """Make the EXDEV cleanup's ``rmtree`` delete one child, then fail.

        *after_first_child* runs between the two, on the holding path, so a
        cell decides what the entry is by the time the removal stops.
        """
        real_rmtree = shutil.rmtree

        def rmtree(path, *args, **kwargs):
            path = Path(path)
            if path.parent != src_store or not path.name.startswith(".migrate-"):
                return real_rmtree(path, *args, **kwargs)
            next(path.iterdir()).unlink()
            after_first_child(path)
            raise PermissionError(errno.EACCES, "Permission denied (injected)", str(path))

        monkeypatch.setattr(shutil, "rmtree", rmtree)

    # ── item 1: a removal that stops is worded from what is there after it ──

    def test_a_removal_that_stops_on_an_unreadable_entry_gives_no_removal_advice(
        self, two_projects, monkeypatch
    ):
        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        TestRollbackIdentityGaps._exdev(monkeypatch)
        faults = LstatFaults(monkeypatch)
        self._holding_rmtree(monkeypatch, src_store, faults.denied.add)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.denied.clear()
        message = str(exc_info.value)
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert f"Remove {parked[0]} manually" not in message
        assert "did not finish" in message
        assert "could not be verified" in message
        # The removal advice names the entry it is about, never the destination
        # named just before it, which holds the artifact.
        assert f"if {parked[0]} is the parked copy, remove it by hand" in message
        assert "remove it by hand" not in message.split(str(parked[0]), 1)[0]

    def test_a_removal_that_stops_on_a_replaced_entry_gives_no_removal_advice(
        self, two_projects, monkeypatch
    ):
        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        aside = src_store / "renamed-aside"
        TestRollbackIdentityGaps._exdev(monkeypatch)

        def replace(path: Path) -> None:
            path.rename(aside)
            path.mkdir()
            (path / "stranger.md").write_text("stranger\n", encoding="utf-8")

        self._holding_rmtree(monkeypatch, src_store, replace)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert (parked[0] / "stranger.md").read_text(encoding="utf-8") == "stranger\n"
        assert f"Remove {parked[0]} manually" not in message
        assert "left untouched" not in message
        assert "did not finish" in message
        assert f"do NOT remove {parked[0]}." in message

    def test_a_removal_that_stops_on_our_entry_says_part_of_it_may_be_gone(
        self, two_projects, monkeypatch
    ):
        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        TestRollbackIdentityGaps._exdev(monkeypatch)
        self._holding_rmtree(monkeypatch, src_store, lambda path: None)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert f"Remove {parked[0]} manually" in message
        assert "may have deleted part of it" in message

    def test_a_removal_that_stops_after_the_entry_is_gone_completes_the_move(
        self, two_projects, monkeypatch
    ):
        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_rmtree = shutil.rmtree
        TestRollbackIdentityGaps._exdev(monkeypatch)
        self._holding_rmtree(monkeypatch, src_store, real_rmtree)

        self._move(two_projects)

        assert not list(src_store.glob(".migrate-*"))
        assert (dst_root / "foo" / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN

    # ── items 2 and 3: a rollback that did not restore is a partial move ──

    @staticmethod
    def _rename_back_fails(monkeypatch, src_dir: Path, before=None) -> None:
        import memtomem.context.migrate as migrate_mod

        real_rename = migrate_mod.rename_no_replace

        def rename(a, b, **kwargs):
            if Path(b) == src_dir:
                if before is not None:
                    before(Path(a))
                raise OSError(errno.EIO, "injected rename-back failure", str(a))
            return real_rename(a, b, **kwargs)

        monkeypatch.setattr(migrate_mod, "rename_no_replace", rename)

    @staticmethod
    def _collision(monkeypatch) -> None:
        import memtomem.context.transfer as transfer_mod

        def promote_collides(claim, dst):
            raise FileExistsError(f"destination already exists: {dst}")

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_collides)

    def test_a_collision_with_a_failed_rename_back_is_a_partial_move(
        self, two_projects, monkeypatch
    ):
        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        self._collision(monkeypatch)
        self._rename_back_fails(monkeypatch, manifest.parent)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert "Do NOT retry" in message
        assert f"{staged[0]} is the entry this transfer created" in message

    def test_a_rename_back_that_fails_on_an_unreadable_entry_says_so_once(
        self, two_projects, monkeypatch, caplog
    ):
        """The entry is checked ONCE after the failed rename, and both reports use it.

        The denial is one-shot: a second check would read the entry as ours, so
        an implementation that probes again — for the survivor log, or for the
        raised text — words one of them differently, or calls the entry a
        surviving copy, and fails here.
        """
        import logging as _logging

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        real_lstat = Path.lstat
        armed: list[Path] = []
        checks: list[Path] = []

        def lstat(path, *args, **kwargs):
            if armed and Path(path) == armed[0]:
                checks.append(Path(path))
                if len(checks) == 1:
                    raise PermissionError(errno.EACCES, "Permission denied (injected)", str(path))
            return real_lstat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "lstat", lstat)
        self._collision(monkeypatch)
        self._rename_back_fails(monkeypatch, manifest.parent, armed.append)
        caplog.set_level(_logging.ERROR)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        messages = [r.getMessage() for r in caplog.records]
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert armed == [staged[0]], armed
        # One check after the failure, shared by the log and the error.
        assert len(checks) == 1, checks
        assert f"{staged[0]} could not be verified" in message
        assert any(
            "rename-back failed" in m and str(staged[0]) in m and "could not be verified" in m
            for m in messages
        ), messages
        assert not any("surviving copy" in m for m in messages), messages
        assert not any("preserved at" in m for m in messages), messages

    def test_a_lost_staging_entry_with_an_occupied_destination_is_a_partial_move(
        self, two_projects, monkeypatch
    ):
        """Nothing of ours is left, and the collision is still not retry-shaped."""
        import memtomem.context.transfer as transfer_mod

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )

        def staging_lost_then_collides(claim, dst):
            shutil.rmtree(claim.path)
            raise FileExistsError(f"destination already exists: {dst}")

        monkeypatch.setattr(transfer_mod, "_promote_move", staging_lost_then_collides)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        message = str(exc_info.value)
        assert "Do NOT retry" in message
        assert "is no longer there" in message
        assert str(manifest.parent) in message

    # ── item 5: on EXDEV, the destination staging copy is named ──

    @pytest.mark.parametrize("fault", ["zeroed", "replaced"])
    def test_exdev_rollback_names_the_destination_staging_copy(
        self, two_projects, monkeypatch, fault
    ):
        import memtomem.context.transfer as transfer_mod
        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        TestRollbackIdentityGaps._exdev(monkeypatch)
        faults = LstatFaults(monkeypatch)

        def promote_fails(claim, dst):
            for holding in src_store.glob(".migrate-*"):
                if fault == "zeroed":
                    faults.zeroed.add(holding)
                else:
                    holding.rename(src_store / "renamed-aside")
                    holding.mkdir()
            raise OSError(errno.EIO, "injected promote failure")

        monkeypatch.setattr(transfer_mod, "_promote_move", promote_fails)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.zeroed.clear()
        message = str(exc_info.value)
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert (staged[0] / "agent.md").read_text(encoding="utf-8") == _AGENT_BODY_CLEAN
        assert f"{staged[0]} is the entry this transfer created" in message
        # The known copy leads, before the holding entry that cannot be used.
        parked = list(src_store.glob(".migrate-*"))
        assert len(parked) == 1, parked
        assert message.index(str(staged[0])) < message.index(str(parked[0]))

    # ── item 4: a failed EXDEV fill names the partial copy it kept ──

    @pytest.mark.parametrize("fault", ["denied", "renamed"])
    def test_a_failed_exdev_fill_names_the_partial_copy(
        self, two_projects, monkeypatch, caplog, fault
    ):
        import logging as _logging

        from helpers import LstatFaults

        manifest = _write_canonical(
            two_projects, "agents", "project_shared", "a", "foo", _AGENT_BODY_CLEAN
        )
        src_store = manifest.parent.parent
        dst_root = _canonical_root(two_projects, "agents", "project_shared", "b")
        TestRollbackIdentityGaps._exdev(monkeypatch)
        faults = LstatFaults(monkeypatch)
        real_copytree = shutil.copytree

        def fill_fails(source, target, *args, **kwargs):
            real_copytree(source, target, *args, **kwargs)
            if fault == "denied":
                faults.denied.add(Path(source))
            else:
                Path(source).rename(src_store / "renamed-aside")
            raise OSError(errno.EIO, "injected fill failure")

        monkeypatch.setattr(shutil, "copytree", fill_fails)
        caplog.set_level(_logging.ERROR)

        with pytest.raises(MigratePartialError) as exc_info:
            self._move(two_projects)

        faults.denied.clear()
        message = str(exc_info.value)
        messages = [r.getMessage() for r in caplog.records]
        staged = list(dst_root.glob(".migrate-*"))
        assert len(staged) == 1, staged
        assert str(staged[0]) in message
        assert not any("only thing left" in m for m in messages), messages
        assert not any("gone or is no longer" in m for m in messages), messages
        if fault == "denied":
            assert any("could not be verified" in m and str(staged[0]) in m for m in messages)
