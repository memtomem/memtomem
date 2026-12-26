"""settings-copy, settings-migrate and the web rule routes write through a
symlinked settings file instead of replacing it (#3023).

#3021 fixed the sync (``generate_all_settings``); these three writers renamed
their tempfile onto the configured path, so a settings file linked into a
dotfiles repository became a regular file, the writer reported success and the
dotfiles copy never changed. Each one now writes the link's destination, checks
every leg's link before its first write, judges host writes on the destination,
and takes the destination's lock sidecar beside the configured path's, checking
the link again under the locks.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from memtomem.cli import context_cmd
from memtomem.context import settings as settings_mod
from memtomem.context import settings_copy as copy_mod
from memtomem.context import settings_migrate as migrate_mod
from memtomem.context._atomic import _file_lock, _lock_path_for
from memtomem.context.settings import CANONICAL_SETTINGS_FILE
from memtomem.context.settings_copy import apply_hook_copy, plan_hook_copy
from memtomem.context.settings_migrate import apply_migration, plan_migration
from memtomem.web.routes import settings_sync

from .helpers import set_home

pytestmark = pytest.mark.requires_symlinks

_INNER = {"type": "command", "command": "echo hi", "timeout": 5}
_RULE = {"matcher": "Bash", "hooks": [_INNER]}
_DRIFTED = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo drifted"}]}
_EMPTY = '{"hooks": {}}\n'


def _write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _link(link: Path, destination: Path) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(destination)
    return link


def _file(path: Path, text: str = _EMPTY) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _last_lock(*paths: Path) -> Path:
    """The sidecar a writer locking *paths* takes last (sorted by text)."""
    return sorted({_lock_path_for(p) for p in paths}, key=str)[-1]


def _tempfiles(*dirs: Path) -> list[str]:
    return sorted(str(p) for d in dirs if d.is_dir() for p in d.glob(".*.tmp"))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    set_home(monkeypatch, home)
    return home


def _project(tmp_path: Path, name: str, *, canonical: bool = True) -> Path:
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    (root / ".memtomem").mkdir()
    (root / ".claude").mkdir()
    if canonical:
        _write(root / CANONICAL_SETTINGS_FILE, {"hooks": {"PreToolUse": [_RULE]}})
    return root.resolve()


@contextlib.contextmanager
def _at_lock(module, lock_path: Path, action):
    """Run *action* the moment *module* takes the sidecar *lock_path*: another
    writer finishing while this one waited for its lock."""
    real_lock = module._file_lock

    @contextlib.contextmanager
    def lock(path, *, timeout=None):
        if path == lock_path:
            action()
        with real_lock(path, timeout=timeout):
            yield

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(module, "_file_lock", lock)
        yield


# ── settings-copy (engine) ───────────────────────────────────────────


def _copy_plan(src: Path, dst: Path, scope: str):
    return plan_hook_copy(
        src, event="PreToolUse", matcher="Bash", dst_project_root=dst, dst_scope=scope
    )


def test_copy_writes_through_a_symlinked_tier(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    destination = _file(dst / "config" / "local.json")
    link = _link(dst / ".claude" / "settings.local.json", destination)

    result = apply_hook_copy(_copy_plan(src, dst, "project_local"), surface="test")

    assert result.warnings == []
    assert result.canonical_written and result.target_written
    assert link.is_symlink()
    assert "echo hi" in _text(destination)


def test_copy_writes_through_a_symlinked_canonical(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    destination = _file(dst / "config" / "canonical.json")
    link = _link(dst / CANONICAL_SETTINGS_FILE, destination)

    result = apply_hook_copy(_copy_plan(src, dst, "project_local"), surface="test")

    assert result.warnings == []
    assert link.is_symlink()
    assert "echo hi" in _text(destination)


@pytest.mark.parametrize("shape", ["dangling", "loop", "directory"])
def test_copy_refuses_an_unwritable_tier_link_before_either_write(shape, home, tmp_path):
    """The tier is the second leg: refusing it after the canonical was written
    would leave a canonical-only copy. It is refused at plan time instead."""
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    link = dst / ".claude" / "settings.local.json"
    if shape == "dangling":
        link.symlink_to(dst / "nowhere" / "local.json")
    elif shape == "loop":
        link.symlink_to(link)
    else:
        (dst / "adir").mkdir()
        link.symlink_to(dst / "adir")

    with pytest.raises(ValueError, match="symbolic link that cannot be written through"):
        _copy_plan(src, dst, "project_local")

    assert not (dst / CANONICAL_SETTINGS_FILE).exists()
    assert link.is_symlink()
    assert _tempfiles(dst / ".memtomem", dst / ".claude") == []


def test_copy_refuses_legs_that_are_one_file(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    canonical = _file(dst / CANONICAL_SETTINGS_FILE)
    _link(dst / ".claude" / "settings.local.json", canonical)

    with pytest.raises(ValueError, match="same file as the project_local tier"):
        _copy_plan(src, dst, "project_local")

    assert _text(canonical) == _EMPTY


def test_copy_host_writes_are_judged_on_the_destination(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    tier_out = _file(home / "dotfiles" / "local.json")
    tier = _link(dst / ".claude" / "settings.local.json", tier_out)
    canonical_out = _file(home / "dotfiles" / "canonical.json")
    canonical = _link(dst / CANONICAL_SETTINGS_FILE, canonical_out)

    plan = _copy_plan(src, dst, "project_local")

    assert plan.host_write_paths == {
        canonical: canonical_out.resolve(),
        tier: tier_out.resolve(),
    }


def test_copy_user_tier_linked_into_the_project_is_not_a_host_write(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    _link(home / ".claude" / "settings.json", _file(dst / "config" / "user.json"))

    assert _copy_plan(src, dst, "user").host_write_paths == {}


def test_copy_refuses_a_host_leg_that_became_pending_without_approval(home, tmp_path):
    """Approval covers the legs that were shown. The user tier carried the rule
    at plan time (nothing to write there, so not listed) and lost it while the
    copy waited for its lock: writing it now would be a host write nobody
    confirmed."""
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    canonical_out = _file(home / "dotfiles" / "canonical.json")
    _link(dst / CANONICAL_SETTINGS_FILE, canonical_out)
    user = home / ".claude" / "settings.json"
    _write(user, {"hooks": {"PreToolUse": [_RULE]}})
    plan = _copy_plan(src, dst, "user")
    assert set(plan.host_write_paths) == {dst / CANONICAL_SETTINGS_FILE}

    with _at_lock(copy_mod, _lock_path_for(user), lambda: _file(user, _EMPTY)):
        result = apply_hook_copy(
            plan, surface="test", approved_host_paths=frozenset(plan.host_write_paths.values())
        )

    assert not result.canonical_written and not result.target_written
    assert any("not confirmed" in w for w in result.warnings), result.warnings
    assert _text(canonical_out) == _EMPTY
    assert _text(user) == _EMPTY


def test_copy_aborts_a_link_repointed_while_it_waited(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    old = _file(dst / "config" / "old.json")
    new = _file(dst / "config" / "new.json")
    link = _link(dst / ".claude" / "settings.local.json", old)
    plan = _copy_plan(src, dst, "project_local")

    def repoint():
        link.unlink()
        link.symlink_to(new)

    with _at_lock(copy_mod, _lock_path_for(link), repoint):
        result = apply_hook_copy(plan, surface="test")

    assert not result.canonical_written and not result.target_written
    assert any("repointed" in w for w in result.warnings), result.warnings
    assert not (dst / CANONICAL_SETTINGS_FILE).exists()
    assert _text(old) == _EMPTY and _text(new) == _EMPTY


def test_copy_takes_the_destination_sidecar(home, tmp_path, monkeypatch):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    destination = _file(dst / "config" / "local.json")
    _link(dst / ".claude" / "settings.local.json", destination)
    monkeypatch.setattr(copy_mod, "_SETTINGS_LOCK_BUDGET_S", 0.3)

    with _file_lock(_lock_path_for(destination), timeout=1.0):
        held = apply_hook_copy(_copy_plan(src, dst, "project_local"), surface="test")

    assert not held.canonical_written and not held.target_written
    assert any("acquisition budget" in w for w in held.warnings), held.warnings
    assert _text(destination) == _EMPTY


def test_copy_reports_a_destination_sidecar_that_cannot_be_opened(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    destination = _file(dst / "config" / "local.json")
    _link(dst / ".claude" / "settings.local.json", destination)
    _lock_path_for(destination).mkdir()

    result = apply_hook_copy(_copy_plan(src, dst, "project_local"), surface="test")

    assert not result.canonical_written and not result.target_written
    assert any("lock" in w and "nothing was written" in w for w in result.warnings), result.warnings
    assert not (dst / CANONICAL_SETTINGS_FILE).exists()


# ── settings-copy (CLI) ──────────────────────────────────────────────


@pytest.fixture
def cli_copy(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    kp = tmp_path / "known_projects.json"

    class _FakeCfg:
        known_projects_path = kp
        experimental_claude_projects_scan = False
        auto_display_configured_projects = True

    monkeypatch.setattr("memtomem.cli.context_cmd.ContextGatewayConfig", lambda: _FakeCfg())
    monkeypatch.chdir(src)
    return {"src": src, "dst": dst}


def _copy_cli(dst: Path, *extra: str, input: str | None = None):
    args = ["settings-copy", "--event", "PreToolUse", "--matcher", "Bash"]
    return CliRunner().invoke(
        context_cmd.context, [*args, "--to-project", str(dst), *extra], input=input
    )


def test_cli_copy_writes_through_a_user_tier_link(cli_copy, home, tmp_path):
    dotfiles = _file(tmp_path / "dotfiles" / "claude.json")
    link = _link(home / ".claude" / "settings.json", dotfiles)

    result = _copy_cli(
        cli_copy["dst"], "--to", "user", "--apply", "--yes", "--confirm-project-shared"
    )

    assert result.exit_code == 0, result.output
    assert link.is_symlink()
    assert "echo hi" in _text(dotfiles)


def test_cli_copy_gates_a_project_tier_linked_into_home(cli_copy, home):
    destination = _file(home / "dotfiles" / "local.json")
    link = _link(cli_copy["dst"] / ".claude" / "settings.local.json", destination)

    result = _copy_cli(
        cli_copy["dst"], "--to", "project_local", "--apply", "--confirm-project-shared", "--json"
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "needs_confirmation"
    assert payload["host_writes"] == [str(link)]
    assert payload["host_write_destinations"] == [str(destination.resolve())]
    assert _text(destination) == _EMPTY
    assert not (cli_copy["dst"] / CANONICAL_SETTINGS_FILE).exists()


# ── settings-migrate (engine) ────────────────────────────────────────


def _migrate_project(tmp_path: Path) -> Path:
    """project_shared carries the canonical rule; it migrates to project_local."""
    root = _project(tmp_path, "proj")
    _write(root / ".claude" / "settings.json", {"hooks": {"PreToolUse": [_RULE]}})
    return root


def _migrate_plan(root: Path):
    return plan_migration(root, source_scope="project_shared", target_scope="project_local")


def test_migrate_writes_through_a_symlinked_target(home, tmp_path):
    root = _migrate_project(tmp_path)
    destination = _file(root / "config" / "local.json")
    link = _link(root / ".claude" / "settings.local.json", destination)

    result = apply_migration(_migrate_plan(root), surface="test")

    assert result.warnings == []
    assert result.target_written and result.source_written
    assert link.is_symlink()
    assert "echo hi" in _text(destination)


def test_migrate_writes_through_a_symlinked_source(home, tmp_path):
    root = _project(tmp_path, "proj")
    destination = root / "config" / "shared.json"
    _write(destination, {"hooks": {"PreToolUse": [_RULE]}})
    link = _link(root / ".claude" / "settings.json", destination)

    result = apply_migration(_migrate_plan(root), surface="test")

    assert result.warnings == []
    assert result.source_written
    assert link.is_symlink()
    assert "echo hi" not in _text(destination)


@pytest.mark.parametrize("leg", ["source", "target"])
@pytest.mark.parametrize("shape", ["dangling", "loop", "directory"])
def test_migrate_refuses_an_unwritable_link_at_plan_time(leg, shape, home, tmp_path):
    """A dangling source used to read as an empty source ("0 entries"); a
    dangling target used to be replaced by a regular file."""
    root = _migrate_project(tmp_path)
    name = "settings.json" if leg == "source" else "settings.local.json"
    link = root / ".claude" / name
    if leg == "source":
        link.unlink()
    if shape == "dangling":
        link.symlink_to(root / "nowhere" / "x.json")
    elif shape == "loop":
        link.symlink_to(link)
    else:
        (root / "adir").mkdir()
        link.symlink_to(root / "adir")

    with pytest.raises(ValueError, match="symbolic link that cannot be written through"):
        _migrate_plan(root)

    assert link.is_symlink()


@pytest.mark.parametrize("leg", ["source", "target"])
def test_migrate_aborts_a_link_repointed_while_it_waited(leg, home, tmp_path):
    root = _migrate_project(tmp_path)
    name = "settings.json" if leg == "source" else "settings.local.json"
    old = root / "config" / "old.json"
    _write(old, {"hooks": {"PreToolUse": [_RULE]}} if leg == "source" else {"hooks": {}})
    new = _file(root / "config" / "new.json")
    link = root / ".claude" / name
    if link.exists():
        link.unlink()
    _link(link, old)
    plan = _migrate_plan(root)
    old_before = _text(old)
    shared_before = _text(root / ".claude" / "settings.json")

    def repoint():
        link.unlink()
        link.symlink_to(new)

    with _at_lock(migrate_mod, _lock_path_for(link), repoint):
        result = apply_migration(plan, surface="test")

    assert not result.target_written and not result.source_written
    assert any("repointed" in w for w in result.warnings), result.warnings
    assert _text(old) == old_before and _text(new) == _EMPTY
    if leg == "target":
        assert _text(root / ".claude" / "settings.json") == shared_before
    else:
        assert not (root / ".claude" / "settings.local.json").exists()


def test_migrate_takes_the_destination_sidecar(home, tmp_path, monkeypatch):
    root = _migrate_project(tmp_path)
    destination = _file(root / "config" / "local.json")
    _link(root / ".claude" / "settings.local.json", destination)
    monkeypatch.setattr(migrate_mod, "_SETTINGS_LOCK_BUDGET_S", 0.3)
    shared_before = _text(root / ".claude" / "settings.json")

    with _file_lock(_lock_path_for(destination), timeout=1.0):
        held = apply_migration(_migrate_plan(root), surface="test")

    assert not held.target_written and not held.source_written
    assert any("acquisition budget" in w for w in held.warnings), held.warnings
    assert _text(destination) == _EMPTY
    assert _text(root / ".claude" / "settings.json") == shared_before


# ── settings-migrate (CLI host gate) ─────────────────────────────────


def _migrate_cli(root: Path, monkeypatch: pytest.MonkeyPatch, *extra: str):
    monkeypatch.chdir(root)
    return CliRunner().invoke(
        context_cmd.settings_migrate_cmd,
        ["--from=project_shared", "--to=project_local", "--apply", "--json", *extra],
    )


def test_cli_migrate_gates_a_target_linked_into_home(home, tmp_path, monkeypatch):
    """Compatibility pin: this already held on the base (``_is_within``
    resolves the link); it must keep holding."""
    root = _migrate_project(tmp_path)
    destination = _file(home / "dotfiles" / "local.json")
    _link(root / ".claude" / "settings.local.json", destination)

    result = _migrate_cli(root, monkeypatch, "--confirm-project-shared")

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["status"] == "needs_confirmation"
    assert _text(destination) == _EMPTY


def test_cli_migrate_gates_the_path_the_plan_captured(home, tmp_path, monkeypatch):
    """The gate judges the write path the plan recorded and the apply
    rechecks, not a fresh reading of the link: a link pointing into HOME when
    planned and back inside the project when the gate looks is still gated."""
    root = _migrate_project(tmp_path)
    outside = _file(home / "dotfiles" / "local.json")
    inside = _file(root / "config" / "local.json")
    link = _link(root / ".claude" / "settings.local.json", outside)
    real_plan = context_cmd.plan_migration

    def plan_then_repoint(*args, **kwargs):
        plan = real_plan(*args, **kwargs)
        link.unlink()
        link.symlink_to(inside)
        return plan

    monkeypatch.setattr(context_cmd, "plan_migration", plan_then_repoint)
    result = _migrate_cli(root, monkeypatch, "--confirm-project-shared")

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "needs_confirmation"
    assert payload["host_write_destinations"] == [str(outside.resolve())]
    assert _text(outside) == _EMPTY and _text(inside) == _EMPTY


# ── web inline rule routes ───────────────────────────────────────────


def _answer(resp) -> tuple[int, dict]:
    if isinstance(resp, JSONResponse):
        return resp.status_code, json.loads(resp.body)
    return 200, resp


def _rule_project(tmp_path: Path) -> Path:
    """Canonical carries ``_RULE``; the project_shared tier a drifted rule."""
    root = _project(tmp_path, "proj")
    return root


def _drifted() -> dict:
    return {"hooks": {"PreToolUse": [_DRIFTED]}}


async def _resolve(root: Path, scope: str = "project_shared"):
    return await settings_sync.resolve_conflict(
        settings_sync.ResolveRequest(event="PreToolUse", matcher="Bash"),
        project_root=root,
        target_scope=scope,
    )


async def _delete(root: Path, target: Path, scope: str):
    body = settings_sync.RuleActionRequest(
        event="PreToolUse",
        matcher="Bash",
        rule_index=0,
        rule_hash=settings_sync._rule_hash(_DRIFTED),
        target_mtime_ns=str(target.stat().st_mtime_ns),
    )
    return await settings_sync.delete_target_rule(body, project_root=root, target_scope=scope)


async def _promote(root: Path, target: Path):
    canonical = root / CANONICAL_SETTINGS_FILE
    body = settings_sync.RuleActionRequest(
        event="PreToolUse",
        matcher="Edit",
        rule_index=0,
        rule_hash=settings_sync._rule_hash({"matcher": "Edit", "hooks": [_INNER]}),
        target_mtime_ns=str(target.stat().st_mtime_ns),
        canonical_mtime_ns=str(canonical.stat().st_mtime_ns) if canonical.is_file() else None,
    )
    return await settings_sync.promote_target_rule(
        body, project_root=root, target_scope="project_shared"
    )


@pytest.mark.anyio
async def test_resolve_writes_through_a_symlinked_tier(home, tmp_path):
    root = _rule_project(tmp_path)
    destination = root / "config" / "claude.json"
    _write(destination, _drifted())
    link = _link(root / ".claude" / "settings.json", destination)

    status, body = _answer(await _resolve(root))

    assert status == 200, body
    assert link.is_symlink()
    assert "echo hi" in _text(destination)


@pytest.mark.anyio
async def test_delete_writes_through_a_user_tier_linked_into_dotfiles(home, tmp_path):
    root = _rule_project(tmp_path)
    dotfiles = tmp_path / "dotfiles" / "claude.json"
    _write(dotfiles, _drifted())
    link = _link(home / ".claude" / "settings.json", dotfiles)

    status, body = _answer(await _delete(root, link, "user"))

    assert status == 200, body
    assert link.is_symlink()
    assert "echo drifted" not in _text(dotfiles)


@pytest.mark.anyio
async def test_promote_writes_through_a_symlinked_canonical(home, tmp_path):
    root = _rule_project(tmp_path)
    destination = root / "config" / "canonical.json"
    _write(destination, {"hooks": {"PreToolUse": [_RULE]}})
    canonical = root / CANONICAL_SETTINGS_FILE
    canonical.unlink()
    _link(canonical, destination)
    target = root / ".claude" / "settings.json"
    _write(target, {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [_INNER]}]}})

    status, body = _answer(await _promote(root, target))

    assert status == 200, body
    assert canonical.is_symlink()
    assert '"Edit"' in _text(destination)


@pytest.mark.anyio
@pytest.mark.parametrize("which", ["tier", "canonical"])
async def test_a_project_side_file_linked_outside_the_project_is_refused(which, home, tmp_path):
    """These routes have no host-write confirmation, so a project-side write
    that would land outside the project is refused rather than made. The
    reason names the file by its tier, never by where the link points."""
    root = _rule_project(tmp_path)
    outside = tmp_path / "elsewhere" / "secret-location" / "settings.json"
    target = root / ".claude" / "settings.json"
    if which == "tier":
        _write(outside, _drifted())
        _link(target, outside)
    else:
        _write(outside, {"hooks": {"PreToolUse": [_RULE]}})
        canonical = root / CANONICAL_SETTINGS_FILE
        canonical.unlink()
        _link(canonical, outside)
        _write(target, {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [_INNER]}]}})
    before = _text(outside)

    status, body = _answer(await (_resolve(root) if which == "tier" else _promote(root, target)))

    assert status == 409, body
    assert body["reason_code"] == "settings_link_outside_project"
    assert body["status"] == "aborted"
    assert "secret-location" not in json.dumps(body)
    assert _text(outside) == before


@pytest.mark.anyio
@pytest.mark.parametrize("shape", ["dangling", "loop", "directory"])
async def test_delete_refuses_an_unwritable_link_with_a_conflict(shape, home, tmp_path):
    """Was a 404 ("does not exist") for every one of these."""
    root = _rule_project(tmp_path)
    link = root / ".claude" / "settings.json"
    hidden = tmp_path / "secret-location"
    if shape == "dangling":
        link.symlink_to(hidden / "gone.json")
    elif shape == "loop":
        link.symlink_to(link)
    else:
        hidden.mkdir()
        link.symlink_to(hidden)
    body = settings_sync.RuleActionRequest(
        event="PreToolUse", matcher="Bash", rule_index=0, rule_hash="x"
    )

    status, payload = _answer(
        await settings_sync.delete_target_rule(
            body, project_root=root, target_scope="project_shared"
        )
    )

    assert status == 409, payload
    assert payload["reason_code"] == "settings_link_unwritable"
    assert "secret-location" not in json.dumps(payload)
    assert link.is_symlink()


@pytest.mark.anyio
async def test_a_link_that_breaks_while_the_route_waits_is_a_conflict(home, tmp_path):
    root = _rule_project(tmp_path)
    destination = root / "config" / "claude.json"
    _write(destination, _drifted())
    link = _link(root / ".claude" / "settings.json", destination)
    before = _text(destination)

    def break_link():
        link.unlink()
        link.symlink_to(root / "nowhere" / "x.json")

    with _at_lock(settings_sync, _lock_path_for(link), break_link):
        status, body = _answer(await _resolve(root))

    assert status == 409, body
    assert body["reason_code"] == "settings_link_unwritable"
    assert _text(destination) == before
    assert not (root / "nowhere").exists()


@pytest.mark.anyio
async def test_a_link_repointed_while_the_route_waits_is_stale(home, tmp_path):
    """The two files carry the same mtime, so the mtime compare-and-swap alone
    cannot tell them apart: only the link recheck under the lock refuses."""
    root = _rule_project(tmp_path)
    old = root / "config" / "old.json"
    _write(old, _drifted())
    new = root / "config" / "new.json"
    _write(new, _drifted())
    same = old.stat().st_mtime_ns
    os.utime(new, ns=(same, same))
    link = _link(root / ".claude" / "settings.json", old)
    before = _text(old)

    def repoint():
        link.unlink()
        link.symlink_to(new)

    with _at_lock(settings_sync, _lock_path_for(link), repoint):
        status, body = _answer(await _resolve(root))

    assert status == 409, body
    assert body["reason_code"] == "stale_mtime"
    assert _text(old) == before and _text(new) == before


@pytest.mark.anyio
async def test_a_destination_sidecar_that_cannot_be_opened_is_a_conflict(home, tmp_path):
    root = _rule_project(tmp_path)
    dotfiles = tmp_path / "dotfiles" / "claude.json"
    _write(dotfiles, _drifted())
    _link(home / ".claude" / "settings.json", dotfiles)
    _lock_path_for(dotfiles).mkdir()
    before = _text(dotfiles)

    status, body = _answer(await _resolve(root, "user"))

    assert status == 409, body
    assert body["reason_code"] == "settings_lock_unavailable"
    assert "dotfiles" not in json.dumps(body)
    assert _text(dotfiles) == before


@pytest.mark.anyio
async def test_the_route_takes_the_destination_sidecar(home, tmp_path, monkeypatch):
    root = _rule_project(tmp_path)
    dotfiles = tmp_path / "dotfiles" / "claude.json"
    _write(dotfiles, _drifted())
    _link(home / ".claude" / "settings.json", dotfiles)
    monkeypatch.setattr(settings_sync, "_SETTINGS_LOCK_BUDGET_S", 0.3)
    before = _text(dotfiles)

    with _file_lock(_lock_path_for(dotfiles), timeout=1.0):
        with pytest.raises(HTTPException) as caught:
            await _resolve(root, "user")

    assert caught.value.status_code == 503
    assert _text(dotfiles) == before


def test_cli_copy_prompt_names_where_a_linked_host_write_lands(cli_copy, home):
    destination = _file(home / "dotfiles" / "local.json")
    _link(cli_copy["dst"] / ".claude" / "settings.local.json", destination)

    result = _copy_cli(
        cli_copy["dst"], "--to", "project_local", "--apply", "--confirm-project-shared", input="n\n"
    )

    assert result.exit_code == 1, result.output
    assert f"-> {destination.resolve()}" in result.output
    assert _text(destination) == _EMPTY


# ── plans read the files they captured ───────────────────────────────


def _repoint_after_capture(module, link: Path, new: Path):
    """``settings_write_path`` that repoints *link* right after capturing it:
    whatever the plan reads next through the link is another file."""
    real = module.settings_write_path

    def capture(path):
        captured = real(path)
        if path == link:
            link.unlink()
            link.symlink_to(new)
        return captured

    return capture


def test_migrate_plan_reads_the_source_it_captured(home, tmp_path, monkeypatch):
    root = _project(tmp_path, "proj")
    captured = root / "config" / "a.json"
    _write(captured, {"hooks": {"PreToolUse": [_RULE]}})
    other = _file(root / "config" / "b.json")
    link = _link(root / ".claude" / "settings.json", captured)
    monkeypatch.setattr(
        migrate_mod, "settings_write_path", _repoint_after_capture(migrate_mod, link, other)
    )

    plan = _migrate_plan(root)

    assert plan.source_file == captured.resolve()
    assert len(plan.moves) == 1, "the plan read the file the link named after capture"


def test_copy_plan_classifies_the_tier_it_captured(home, tmp_path, monkeypatch):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    captured = dst / "config" / "a.json"
    _write(captured, {"hooks": {"PreToolUse": [_RULE]}})
    other = _file(dst / "config" / "b.json")
    link = _link(dst / ".claude" / "settings.local.json", captured)
    monkeypatch.setattr(
        copy_mod, "settings_write_path", _repoint_after_capture(copy_mod, link, other)
    )

    plan = _copy_plan(src, dst, "project_local")

    assert plan.target_write_path == captured.resolve()
    assert plan.target_state == "exact", "the plan classified the file named after capture"


@pytest.mark.anyio
async def test_promote_checks_freshness_on_the_canonical_it_writes(home, tmp_path, monkeypatch):
    """The client's freshness token was read from the canonical's old
    destination. A link repointed before the route settles the file it writes
    must fail that check, not pass it on the old file and write the new one."""
    root = _rule_project(tmp_path)
    old = root / "config" / "old.json"
    _write(old, {"hooks": {"PreToolUse": [_RULE]}})
    new = root / "config" / "new.json"
    _write(new, {"hooks": {"PreToolUse": [_RULE]}})
    os.utime(new, ns=(1, old.stat().st_mtime_ns + 1_000_000_000))
    canonical = root / CANONICAL_SETTINGS_FILE
    canonical.unlink()
    _link(canonical, old)
    target = root / ".claude" / "settings.json"
    _write(target, {"hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": [_INNER]}]}})
    body = settings_sync.RuleActionRequest(
        event="PreToolUse",
        matcher="Edit",
        rule_index=0,
        rule_hash=settings_sync._rule_hash({"matcher": "Edit", "hooks": [_INNER]}),
        target_mtime_ns=str(target.stat().st_mtime_ns),
        canonical_mtime_ns=str(old.stat().st_mtime_ns),
    )
    real = settings_sync._rule_write_path

    def repoint_then_settle(path, project_root, **kwargs):
        if path == canonical:
            canonical.unlink()
            canonical.symlink_to(new)
        return real(path, project_root, **kwargs)

    monkeypatch.setattr(settings_sync, "_rule_write_path", repoint_then_settle)
    new_before = _text(new)

    status, payload = _answer(
        await settings_sync.promote_target_rule(
            body, project_root=root, target_scope="project_shared"
        )
    )

    assert status == 409, payload
    assert payload["reason_code"] == "stale_mtime"
    assert _text(new) == new_before


@pytest.mark.anyio
async def test_a_repointed_link_reports_the_new_file_token(home, tmp_path):
    root = _rule_project(tmp_path)
    old = root / "config" / "old.json"
    _write(old, _drifted())
    new = root / "config" / "new.json"
    _write(new, _drifted())
    os.utime(new, ns=(1, old.stat().st_mtime_ns + 1_000_000_000))
    link = _link(root / ".claude" / "settings.json", old)

    def repoint():
        link.unlink()
        link.symlink_to(new)

    with _at_lock(settings_sync, _lock_path_for(link), repoint):
        status, body = _answer(await _resolve(root))

    assert status == 409, body
    assert body["mtime_ns"] == str(new.stat().st_mtime_ns)


# ── round 2: canonical aliases, CLI refusals, links breaking at the lock ──


@pytest.mark.parametrize("leg", ["source", "target"])
def test_migrate_refuses_a_tier_linked_to_the_canonical(leg, home, tmp_path):
    """Write-through would append the hook to the canonical, or strip it from
    the canonical in the source clean-up."""
    root = _migrate_project(tmp_path)
    canonical = root / CANONICAL_SETTINGS_FILE
    before = _text(canonical)
    if leg == "source":
        (root / ".claude" / "settings.json").unlink()
        _link(root / ".claude" / "settings.json", canonical)
    else:
        _link(root / ".claude" / "settings.local.json", canonical)

    with pytest.raises(ValueError, match="canonical"):
        _migrate_plan(root)

    assert _text(canonical) == before


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["resolve", "delete"])
async def test_a_tier_linked_to_the_canonical_is_refused(route, home, tmp_path):
    root = _rule_project(tmp_path)
    canonical = root / CANONICAL_SETTINGS_FILE
    _write(canonical, {"hooks": {"PreToolUse": [_DRIFTED]}} if route == "delete" else _drifted())
    link = _link(root / ".claude" / "settings.json", canonical)
    before = _text(canonical)

    if route == "resolve":
        resp = await _resolve(root)
    else:
        resp = await _delete(root, link, "project_shared")
    status, body = _answer(resp)

    assert status == 409, body
    assert body["reason_code"] == "settings_link_aliases_settings"
    assert _text(canonical) == before


def test_cli_migrate_prompt_names_where_a_linked_host_write_lands(home, tmp_path, monkeypatch):
    root = _migrate_project(tmp_path)
    destination = _file(home / "dotfiles" / "local.json")
    _link(root / ".claude" / "settings.local.json", destination)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(
        context_cmd.settings_migrate_cmd,
        ["--from=project_shared", "--to=project_local", "--apply", "--confirm-project-shared"],
        input="n\n",
    )

    assert result.exit_code == 1, result.output
    assert f"-> {destination.resolve()}" in result.output
    assert _text(destination) == _EMPTY


def test_cli_migrate_reports_an_unwritable_link_as_a_json_error(home, tmp_path, monkeypatch):
    root = _migrate_project(tmp_path)
    (root / ".claude" / "settings.local.json").symlink_to(root / "nowhere" / "x.json")
    before = _text(root / ".claude" / "settings.json")

    result = _migrate_cli(root, monkeypatch, "--confirm-project-shared", "--yes")

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "error"
    assert "symbolic link that cannot be written through" in payload["error"]
    assert _text(root / ".claude" / "settings.json") == before


def _break(link: Path, target: Path):
    def action():
        link.unlink()
        link.symlink_to(target)

    return action


def test_copy_tier_link_breaking_at_the_last_lock_writes_nothing(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    destination = _file(dst / "config" / "local.json")
    link = _link(dst / ".claude" / "settings.local.json", destination)
    plan = _copy_plan(src, dst, "project_local")
    last = _last_lock(
        plan.dst_canonical_path,
        plan.canonical_write_path,
        plan.dst_target_path,
        plan.target_write_path,
    )

    with _at_lock(copy_mod, last, _break(link, dst / "nowhere" / "x.json")):
        result = apply_hook_copy(plan, surface="test")

    assert not result.canonical_written and not result.target_written
    assert any("cannot be written through" in w for w in result.warnings), result.warnings
    assert not (dst / CANONICAL_SETTINGS_FILE).exists()
    assert _text(destination) == _EMPTY
    assert not (dst / "nowhere").exists()
    assert _tempfiles(dst / ".memtomem", dst / ".claude", dst / "config") == []


def test_migrate_source_link_breaking_at_the_last_lock_writes_nothing(home, tmp_path):
    root = _project(tmp_path, "proj")
    destination = root / "config" / "shared.json"
    _write(destination, {"hooks": {"PreToolUse": [_RULE]}})
    link = _link(root / ".claude" / "settings.json", destination)
    plan = _migrate_plan(root)
    before = _text(destination)
    last = _last_lock(plan.target_path, plan.target_file, plan.source_path, plan.source_file)

    with _at_lock(migrate_mod, last, _break(link, root / "nowhere" / "x.json")):
        result = apply_migration(plan, surface="test")

    assert not result.target_written and not result.source_written
    assert any("cannot be written through" in w for w in result.warnings), result.warnings
    assert _text(destination) == before
    assert not (root / ".claude" / "settings.local.json").exists()
    assert _tempfiles(root / ".claude", root / "config") == []


# ── one rule: a write never lands on another settings file of the project ──


def test_migrate_refuses_a_private_tier_linked_to_the_shared_tier(home, tmp_path):
    """A user -> project_local migration would write the tracked
    project_shared file without its consent or privacy scan."""
    root = _project(tmp_path, "proj")
    _write(home / ".claude" / "settings.json", {"hooks": {"PreToolUse": [_RULE]}})
    shared = _file(root / ".claude" / "settings.json")
    _link(root / ".claude" / "settings.local.json", shared)

    with pytest.raises(ValueError, match="project_shared tier"):
        plan_migration(root, source_scope="user", target_scope="project_local")

    assert _text(shared) == _EMPTY


def test_copy_refuses_a_private_tier_linked_to_the_shared_tier(home, tmp_path):
    src, dst = _project(tmp_path, "src"), _project(tmp_path, "dst", canonical=False)
    shared = _file(dst / ".claude" / "settings.json")
    _link(dst / ".claude" / "settings.local.json", shared)

    with pytest.raises(ValueError, match="project_shared tier"):
        _copy_plan(src, dst, "project_local")

    assert _text(shared) == _EMPTY
    assert not (dst / CANONICAL_SETTINGS_FILE).exists()


@pytest.mark.anyio
async def test_a_user_tier_linked_to_a_project_tier_is_refused(home, tmp_path):
    root = _rule_project(tmp_path)
    shared = root / ".claude" / "settings.json"
    _write(shared, _drifted())
    link = _link(home / ".claude" / "settings.json", shared)
    before = _text(shared)

    status, body = _answer(await _delete(root, link, "user"))

    assert status == 409, body
    assert body["reason_code"] == "settings_link_aliases_settings"
    assert _text(shared) == before


def test_migrate_rechecks_the_canonical_alias_under_its_locks(home, tmp_path):
    """The canonical's link repointed onto the source while the migration
    waited: the clean-up would strip the canonical definitions."""
    root = _project(tmp_path, "proj", canonical=False)
    canon_file = root / "config" / "canon.json"
    _write(canon_file, {"hooks": {"PreToolUse": [_RULE]}})
    canonical = _link(root / CANONICAL_SETTINGS_FILE, canon_file)
    source = root / ".claude" / "settings.json"
    _write(source, {"hooks": {"PreToolUse": [_RULE]}})
    plan = _migrate_plan(root)
    assert plan.moves
    before = _text(source)
    last = _last_lock(plan.target_path, plan.target_file, plan.source_path, plan.source_file)

    with _at_lock(migrate_mod, last, _break(canonical, source)):
        result = apply_migration(plan, surface="test")

    assert not result.target_written and not result.source_written
    assert any("canonical settings" in w for w in result.warnings), result.warnings
    assert _text(source) == before
    assert not (root / ".claude" / "settings.local.json").exists()


@pytest.mark.anyio
async def test_the_route_rechecks_the_alias_under_its_lock(home, tmp_path):
    root = _project(tmp_path, "proj", canonical=False)
    canon_file = root / "config" / "canon.json"
    _write(canon_file, {"hooks": {"PreToolUse": [_RULE]}})
    canonical = _link(root / CANONICAL_SETTINGS_FILE, canon_file)
    target = root / ".claude" / "settings.json"
    _write(target, _drifted())
    before = _text(target)

    with _at_lock(settings_sync, _lock_path_for(target), _break(canonical, target)):
        status, body = _answer(await _resolve(root))

    assert status == 409, body
    assert body["reason_code"] == "settings_link_aliases_settings"
    assert _text(target) == before


@pytest.mark.anyio
async def test_a_project_rooted_at_home_still_edits_its_shared_tier(home):
    """There the project_shared and user tiers are one path, with no link
    involved: not an alias."""
    _write(home / CANONICAL_SETTINGS_FILE, {"hooks": {"PreToolUse": [_RULE]}})
    shared = home / ".claude" / "settings.json"
    _write(shared, _drifted())

    status, body = _answer(await _delete(home.resolve(), shared, "project_shared"))

    assert status == 200, body
    assert "echo drifted" not in _text(shared)


@pytest.mark.anyio
async def test_resolve_stale_rule_survives_a_link_breaking_after_the_read(
    home, tmp_path, monkeypatch
):
    """The stale-rule 409 reports the file the route read; statting the
    configured link instead raised on a link broken after the read (a 500)."""
    root = _rule_project(tmp_path)
    destination = root / "config" / "claude.json"
    _write(destination, _drifted())
    link = _link(root / ".claude" / "settings.json", destination)
    real_load = settings_sync._safe_load_json

    def load_then_break(path):
        doc = real_load(path)
        if path == destination:
            link.unlink()
            link.symlink_to(root / "nowhere" / "x.json")
        return doc

    monkeypatch.setattr(settings_sync, "_safe_load_json", load_then_break)
    stamped = settings_sync._stamp_status_markers({"hooks": {"PreToolUse": [_RULE]}})
    proposed_hash = settings_sync._rule_hash(stamped["hooks"]["PreToolUse"][0])
    before = _text(destination)

    status, body = _answer(
        await settings_sync.resolve_conflict(
            settings_sync.ResolveRequest(
                event="PreToolUse",
                matcher="Bash",
                rule_index=0,
                rule_hash="not-the-current-rule",
                proposed_hash=proposed_hash,
            ),
            project_root=root,
            target_scope="project_shared",
        )
    )

    assert status == 409, body
    assert body["reason_code"] == "stale_rule"
    assert body["mtime_ns"] == str(destination.stat().st_mtime_ns)
    assert _text(destination) == before


@pytest.mark.anyio
@pytest.mark.parametrize("scope", ["project_shared", "user"])
async def test_a_home_reached_through_a_linked_ancestor_is_not_an_alias(
    scope, tmp_path, monkeypatch
):
    """HOME spelled through a symlinked ancestor (``/tmp`` vs ``/private/tmp``,
    a home under a linked mount) while the project root arrives resolved: the
    user and project_shared tiers are still one entry, with no link at it."""
    real = tmp_path / "real"
    home = real / "home"
    (home / ".claude").mkdir(parents=True)
    alias = _link(tmp_path / "alias", real)
    set_home(monkeypatch, alias / "home")
    _write(home / CANONICAL_SETTINGS_FILE, {"hooks": {"PreToolUse": [_RULE]}})
    shared = home / ".claude" / "settings.json"
    _write(shared, _drifted())

    status, body = _answer(await _delete(home.resolve(), shared, scope))

    assert status == 200, body
    assert "echo drifted" not in _text(shared)


def test_the_alias_check_reads_no_home(tmp_path, monkeypatch):
    """It runs inside worker threads that are not pinned to the caller's
    home (#2211), so it must not read one."""
    root = _project(tmp_path, "proj")

    def no_home():
        raise AssertionError("the alias check read the ambient home")

    monkeypatch.setattr(settings_mod, "host_home", no_home)
    shared = root / ".claude" / "settings.json"
    settings_mod.check_settings_alias(shared, shared, root, "project_shared")
    settings_mod.check_settings_alias(shared, shared, root, "user")


# ── #3997: directory-entry alias check, parent links, and lock keys ──


def _is_case_insensitive_fs(path: Path) -> bool:
    return settings_mod._directory_is_case_insensitive(path)


@pytest.mark.anyio
async def test_case_variant_symlink_to_canonical_is_refused(home, tmp_path):
    """On a case-insensitive volume, a tier linked to ``.memtomem/Settings.json``
    addresses the canonical entry and is refused across all writers and sync."""
    if not _is_case_insensitive_fs(tmp_path):
        pytest.skip("requires a case-insensitive filesystem")
    root = _project(tmp_path, "proj")
    canonical = root / CANONICAL_SETTINGS_FILE
    case_variant = root / ".memtomem" / "Settings.json"
    before = _text(canonical)

    _link(root / ".claude" / "settings.json", case_variant)

    with pytest.raises(settings_mod.SettingsAliasError, match="canonical"):
        _migrate_plan(root)

    src = _project(tmp_path, "src")
    with pytest.raises(settings_mod.SettingsAliasError, match="project_shared"):
        _copy_plan(src, root, "project_shared")

    status, body = _answer(await _resolve(root))
    assert status == 409, body
    assert body["reason_code"] == "settings_link_aliases_settings"

    sync_res = settings_mod.generate_all_settings(root, scope="project_shared")
    assert sync_res["claude_settings"].status == "error"
    assert sync_res["claude_settings"].reason_code == "settings_link_aliases_settings"
    assert _text(canonical) == before


@pytest.mark.anyio
async def test_parent_dir_symlink_to_canonical_is_refused(home, tmp_path):
    """With ``.claude -> .memtomem`` (or ``.Memtomem`` on a case-insensitive
    volume), ``.claude/settings.json`` replaces the canonical entry even when
    configured and canonical share no file-level symlink."""
    root = _project(tmp_path, "proj")
    canonical = root / CANONICAL_SETTINGS_FILE
    before = _text(canonical)
    (root / ".claude").rmdir()
    (root / ".claude").symlink_to(root / ".memtomem", target_is_directory=True)

    with pytest.raises(settings_mod.SettingsAliasError, match="canonical"):
        _migrate_plan(root)

    src = _project(tmp_path, "src")
    with pytest.raises(settings_mod.SettingsAliasError, match="project_shared"):
        _copy_plan(src, root, "project_shared")

    status, body = _answer(await _resolve(root))
    assert status == 409, body
    assert body["reason_code"] == "settings_link_aliases_settings"

    sync_res = settings_mod.generate_all_settings(root, scope="project_shared")
    assert sync_res["claude_settings"].status == "error"
    assert sync_res["claude_settings"].reason_code == "settings_link_aliases_settings"
    assert _text(canonical) == before

    # Even when canonical does not exist yet, .claude -> .memtomem is still an alias.
    no_canon = _project(tmp_path, "no_canon", canonical=False)
    (no_canon / ".claude").rmdir()
    (no_canon / ".claude").symlink_to(no_canon / ".memtomem", target_is_directory=True)
    with pytest.raises(settings_mod.SettingsAliasError, match="project_shared"):
        _copy_plan(src, no_canon, "project_shared")

    # Non-Claude generators whose parent links to .memtomem are also refused by sync.
    gem_proj = _project(tmp_path, "gem_proj")
    (gem_proj / ".gemini").symlink_to(gem_proj / ".memtomem", target_is_directory=True)
    gem_sync = settings_mod.generate_all_settings(gem_proj, scope="project_shared")
    assert gem_sync["gemini_settings"].status == "error"
    assert gem_sync["gemini_settings"].reason_code == "settings_link_aliases_settings"
    assert _text(gem_proj / CANONICAL_SETTINGS_FILE) == before

    if _is_case_insensitive_fs(tmp_path):
        ci_proj = _project(tmp_path, "ci_proj")
        (ci_proj / ".claude").rmdir()
        (ci_proj / ".claude").symlink_to(ci_proj / ".Memtomem", target_is_directory=True)
        with pytest.raises(settings_mod.SettingsAliasError, match="project_shared"):
            _copy_plan(src, ci_proj, "project_shared")


def test_missing_destination_alias_respects_directory_case_rules(home, tmp_path):
    """If ``project_shared`` links to missing ``Settings.local.json``, creating
    ``settings.local.json`` is refused on a case-insensitive directory and
    allowed on a case-sensitive directory."""
    root = _project(tmp_path, "proj")
    shared_link = _link(
        root / ".claude" / "settings.json", root / ".claude" / "Settings.local.json"
    )
    src = _project(tmp_path, "src")

    if _is_case_insensitive_fs(tmp_path):
        with pytest.raises(settings_mod.SettingsAliasError, match="project_shared tier"):
            _copy_plan(src, root, "project_local")
        with pytest.raises(settings_mod.SettingsAliasError, match="project_shared tier"):
            plan_migration(root, source_scope="user", target_scope="project_local")
        sync_res = settings_mod.generate_all_settings(root, scope="project_local")
        assert sync_res["claude_settings"].status == "error"
        assert sync_res["claude_settings"].reason_code == "settings_link_aliases_settings"
        assert not (root / ".claude" / "settings.local.json").exists()
        assert shared_link.is_symlink()
    else:
        plan = _copy_plan(src, root, "project_local")
        result = apply_hook_copy(plan, surface="test")
        assert result.target_written
        assert (root / ".claude" / "settings.local.json").exists()


def test_missing_destination_case_insensitive_branch_unit(tmp_path, monkeypatch):
    """Exercises the case-insensitive missing-destination decision directly
    regardless of the host filesystem's own case rule."""
    root = _project(tmp_path, "proj")
    _link(root / ".claude" / "settings.json", root / ".claude" / "Settings.local.json")
    local = root / ".claude" / "settings.local.json"

    monkeypatch.setattr(settings_mod, "_directory_is_case_insensitive", lambda _d: True)
    with pytest.raises(settings_mod.SettingsAliasError, match="project_shared tier"):
        settings_mod.check_settings_alias(local, local, root, "project_local")

    monkeypatch.setattr(settings_mod, "_directory_is_case_insensitive", lambda _d: False)
    settings_mod.check_settings_alias(local, local, root, "project_local")


@pytest.mark.anyio
async def test_symlink_to_distinct_hard_link_of_canonical_is_allowed(home, tmp_path):
    """An atomic write replaces only the hard-link directory entry and leaves
    the canonical file intact, so a tier linked to a hard link is not an alias."""
    root = _project(tmp_path, "proj", canonical=False)
    canonical = root / CANONICAL_SETTINGS_FILE
    _write(canonical, {"hooks": {"PreToolUse": [_DRIFTED]}})
    before = _text(canonical)
    hardlink = root / "config" / "canon_hardlink.json"
    hardlink.parent.mkdir()
    try:
        os.link(canonical, hardlink)
    except OSError as exc:
        pytest.skip(f"hard links unsupported: {exc}")

    link = _link(root / ".claude" / "settings.json", hardlink)

    status, body = _answer(await _delete(root, link, "project_shared"))
    assert status == 200, body
    assert "echo drifted" not in _text(hardlink)
    assert _text(canonical) == before
    assert link.is_symlink()

    # Sync also writes through the symlinked hard link without touching canonical:
    # atomic replace breaks the hard link onto a new inode and stamps statusMessage
    # on hardlink only.
    os.unlink(hardlink)
    _write(canonical, {"hooks": {"PreToolUse": [_RULE]}})
    canon_before = _text(canonical)
    os.link(canonical, hardlink)
    canon_ino = canonical.stat().st_ino
    sync_res = settings_mod.generate_all_settings(root, scope="project_shared")
    assert sync_res["claude_settings"].status == "ok"
    assert hardlink.stat().st_ino != canon_ino
    assert _text(canonical) == canon_before


@pytest.mark.anyio
async def test_case_different_home_with_relative_symlink_is_not_an_alias(tmp_path, monkeypatch):
    """When ``HOME`` and ``project_root`` differ only in case on a
    case-insensitive volume and ``.claude/settings.json`` is a relative symlink,
    a user-tier write still succeeds while ``user -> project_shared`` refuses."""
    if not _is_case_insensitive_fs(tmp_path):
        pytest.skip("requires a case-insensitive filesystem")
    real_home = tmp_path / "CaseHome"
    (real_home / ".claude").mkdir(parents=True)
    dotfiles = _file(real_home / "dotfiles" / "claude.json", json.dumps(_drifted()))
    set_home(monkeypatch, real_home)
    _write(real_home / CANONICAL_SETTINGS_FILE, {"hooks": {"PreToolUse": [_RULE]}})
    shared = real_home / ".claude" / "settings.json"
    shared.symlink_to(os.path.join("..", "dotfiles", "claude.json"))
    case_root = tmp_path / "casehome"

    status, body = _answer(await _delete(case_root, shared, "user"))
    assert status == 200, body
    assert "echo drifted" not in _text(dotfiles)

    with pytest.raises(ValueError, match="refusing to migrate in-place"):
        plan_migration(case_root, source_scope="user", target_scope="project_shared")


@pytest.mark.anyio
async def test_dangling_canonical_link_through_regular_file_dotdot_does_not_block(home, tmp_path):
    """A dangling canonical link through ``regular-file/../settings.json`` fails
    kernel traversal and must not block writes to ``project_shared``."""
    root = _project(tmp_path, "proj", canonical=False)
    (root / ".claude" / "regular").write_text("", encoding="utf-8")
    target = _file(root / ".claude" / "settings.json", json.dumps(_drifted()))
    _link(
        root / CANONICAL_SETTINGS_FILE,
        Path("..") / ".claude" / "regular" / ".." / "settings.json",
    )

    # Alias check and rule delete pass for project_shared when canonical is the dangling link.
    settings_mod.check_settings_alias(target, target, root, "project_shared")
    status, body = _answer(await _delete(root, target, "project_shared"))
    assert status == 200, body
    assert "echo drifted" not in _text(target)

    # When project_local is the dangling regular-file/.. link, copy and sync to
    # project_shared both succeed cleanly without being blocked by realpath folding.
    proj2 = _project(tmp_path, "proj2")
    (proj2 / ".claude" / "regular").write_text("", encoding="utf-8")
    _link(proj2 / ".claude" / "settings.local.json", Path("regular") / ".." / "settings.json")
    src = _project(tmp_path, "src")
    _write(src / CANONICAL_SETTINGS_FILE, {"hooks": {"Stop": [_RULE]}})
    copy_res = apply_hook_copy(
        plan_hook_copy(
            src, event="Stop", matcher="Bash", dst_project_root=proj2, dst_scope="project_shared"
        ),
        surface="test",
    )
    assert copy_res.target_written
    sync_res = settings_mod.generate_all_settings(proj2, scope="project_shared")
    assert sync_res["claude_settings"].status == "ok"


def test_lock_keys_normalize_across_parent_links_and_case_variants(tmp_path, monkeypatch):
    """``settings_lock_paths`` collapses parent-symlink and case spellings to one
    canonical lock path so a single writer never self-deadlocks and separate
    spellings exclude each other."""
    real_root = _project(tmp_path, "MyProj")
    alias_root = tmp_path / "alias_proj"
    alias_root.symlink_to(real_root, target_is_directory=True)
    shared = real_root / ".claude" / "settings.json"
    _file(shared, json.dumps({"hooks": {}}))

    via_alias = alias_root / ".claude" / "settings.json"
    locks = settings_mod.settings_lock_paths((shared, shared), (via_alias, via_alias))
    assert len(locks) == 1

    # Sync with a parent-linked project root holding the real-root lock must contend,
    # not acquire a second sidecar.
    _write(real_root / CANONICAL_SETTINGS_FILE, {"hooks": {"PreToolUse": [_RULE]}})
    monkeypatch.setattr(settings_mod, "_SETTINGS_LOCK_BUDGET_S", 0.2)
    with _file_lock(locks[0], timeout=1.0):
        held = settings_mod.generate_all_settings(alias_root, scope="project_shared")
    assert held["claude_settings"].status == "aborted"

    if _is_case_insensitive_fs(tmp_path):
        ci_existing = tmp_path / "myproj" / ".Claude" / "Settings.json"
        ci_locks = settings_mod.settings_lock_paths((shared, shared), (ci_existing, ci_existing))
        assert ci_locks == locks

        missing_a = real_root / ".claude" / "Missing.local.json"
        missing_b = tmp_path / "myproj" / ".Claude" / "missing.local.json"
        missing_locks = settings_mod.settings_lock_paths(
            (missing_a, missing_a), (missing_b, missing_b)
        )
        assert len(missing_locks) == 1


def test_sync_rechecks_alias_under_lock(home, tmp_path):
    """If ``canonical`` is repointed onto the sync target while waiting on its
    lock, the under-lock alias recheck refuses with nothing written."""
    root = _project(tmp_path, "proj", canonical=False)
    canon_file = _file(
        root / "config" / "canon.json", json.dumps({"hooks": {"PreToolUse": [_RULE]}})
    )
    canonical = _link(root / CANONICAL_SETTINGS_FILE, canon_file)
    target = _file(root / ".claude" / "settings.json", json.dumps(_drifted()))
    before = _text(target)

    with _at_lock(settings_mod, _lock_path_for(target), _break(canonical, target)):
        results = settings_mod.generate_all_settings(root, scope="project_shared")

    assert results["claude_settings"].status == "error"
    assert results["claude_settings"].reason_code == "settings_link_aliases_settings"
    assert _text(target) == before
