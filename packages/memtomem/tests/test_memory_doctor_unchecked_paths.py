"""``mm memory doctor`` and a path whose ``stat`` the OS refuses (#4438).

``Path.is_file()``, ``.exists()`` and ``.is_dir()`` raise ``PermissionError``
for such a path on Python 3.12 and 3.13 and answer ``False`` on 3.14. The first
ended the whole report; the second called a live file deleted and let
``--fix`` offer its pointer line. Each case here runs twice where it can: with
a real mode-000 directory, and with ``os.stat`` raising for the same paths, so
the raising shape is exercised whichever interpreter runs the suite.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

import memtomem.cli.memory_doctor_cmd as mod
from memtomem.cli import cli
from memtomem.config import Mem2MemConfig
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.storage.sqlite_helpers import norm_path
from test_memory_doctor import _findings_by_check, _insert_chunk

_NO_REAL_DENIAL = sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0)
_real_denial = pytest.mark.skipif(
    _NO_REAL_DENIAL, reason="mode bits do not deny a stat on Windows or to root"
)
_INDEX = "- [Ok](ok.md) — a\n- [In](sub/in.md) — b\n"


@pytest.fixture
def deny(monkeypatch, request):
    """``deny(directory, how)``: refuse every look inside *directory* until the test ends."""
    restore: list[tuple[Path, int]] = []

    def deny_(directory: Path, how: str, *, mode: int = 0) -> None:
        if how == "chmod":
            restore.append((directory, directory.stat().st_mode & 0o7777))
            directory.chmod(mode)
            return
        prefix = os.path.realpath(directory) + os.sep
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)):
                text = os.fsdecode(os.fspath(path))
                # "literal" refuses only a path spelled under the directory.
                seen = text if how == "literal" else os.path.realpath(text)
                if seen.startswith(prefix):
                    raise PermissionError(errno.EACCES, "Permission denied", text)
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)

    def undo() -> None:
        for directory, mode in reversed(restore):
            directory.chmod(mode)

    request.addfinalizer(undo)
    return deny_


_HOW = [pytest.param("chmod", marks=_real_denial), "patched"]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A ``claude-memory`` dir, a second plain root, and an empty store.

    Returns ``(config, mem_dir, other_dir)``. ``mem_dir`` holds ``ok.md`` and
    ``sub/in.md``, both listed in ``MEMORY.md``.
    """
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    mem_dir = tmp_path / ".claude" / "projects" / "-denied-proj" / "memory"
    (mem_dir / "sub").mkdir(parents=True)
    other_dir = tmp_path / "notes"
    other_dir.mkdir()
    for note in (mem_dir / "ok.md", mem_dir / "sub" / "in.md", other_dir / "n.md"):
        note.write_text(f"# {note.name}\n\nbody\n", encoding="utf-8")
    (mem_dir / "MEMORY.md").write_text(_INDEX, encoding="utf-8")
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "doctor.db"
    config.indexing.memory_dirs = [mem_dir, other_dir]
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: config)
    return config, mem_dir, other_dir


async def _index_rows(config: Mem2MemConfig, *sources: Path, hold: Path | None = None) -> None:
    backend = SqliteBackend(
        config.storage, dimension=0, embedding_provider="none", embedding_model=""
    )
    await backend.initialize()
    try:
        for number, source in enumerate(sources):
            _insert_chunk(backend, chunk_id=f"c{number}", source_file=source)
        if hold is not None:
            assert await backend.hold_source(hold, "watch_reindex_unresolved")
    finally:
        await backend.close()


def _reports(config: Mem2MemConfig, *dirs: Path) -> dict[str, mod.DirReport]:
    reports = mod._gather_reports(config=config, inspect_dirs=list(dirs))
    return {r.path: r for r in reports}


def _unchecked(report: mod.DirReport) -> list[str]:
    finding = _findings_by_check(report)["unchecked_path"]
    assert finding.severity == "warn"
    return finding.items


def _resolved(path: Path) -> str:
    return str(Path(norm_path(path)))


# ── The default report ──────────────────────────────────────────────


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("how", _HOW)
async def test_a_link_to_a_denied_file_is_named_and_the_report_goes_on(env, deny, tmp_path, how):
    config, mem_dir, other_dir = env
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "real.md").write_text("# real\n\nbody\n", encoding="utf-8")
    (mem_dir / "lnk.md").symlink_to(vault / "real.md")
    await _index_rows(config, mem_dir / "ok.md", mem_dir / "sub" / "in.md")
    deny(vault, how)

    reports = _reports(config, mem_dir, other_dir)

    report = reports[str(mem_dir.resolve())]
    assert _unchecked(report) == [f"{mem_dir.resolve() / 'lnk.md'} [PermissionError]"]
    assert (report.db_covered, report.disk_indexable) == (2, 2)
    assert reports[str(other_dir.resolve())].disk_indexable == 1


@pytest.mark.parametrize("how", _HOW)
async def test_an_indexed_file_in_a_denied_directory_is_not_called_deleted(env, deny, how):
    config, mem_dir, other_dir = env
    await _index_rows(config, mem_dir / "ok.md", mem_dir / "sub" / "in.md")
    deny(mem_dir / "sub", how)

    reports = _reports(config, mem_dir, other_dir)

    report = reports[str(mem_dir.resolve())]
    by = _findings_by_check(report)
    assert "stale_source" not in by
    assert "broken_link" not in by
    assert _unchecked(report) == sorted(
        [
            f"{_resolved(mem_dir / 'sub' / 'in.md')} [PermissionError]",
            "MEMORY.md L2 → sub/in.md [PermissionError]",
        ]
    )
    assert report.exists and not report.unreadable
    assert reports[str(other_dir.resolve())].disk_indexable == 1


@pytest.mark.parametrize("how", _HOW)
async def test_json_carries_the_finding_and_exit_code_stays_zero(env, deny, how):
    config, mem_dir, _other = env
    await _index_rows(config, mem_dir / "ok.md", mem_dir / "sub" / "in.md")
    deny(mem_dir / "sub", how)

    result = CliRunner().invoke(cli, ["memory", "doctor", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    (entry,) = [d for d in payload["dirs"] if d["path"] == str(mem_dir.resolve())]
    assert entry["exists"] is True
    (finding,) = [f for f in entry["findings"] if f["check"] == "unchecked_path"]
    assert (finding["severity"], finding["count"]) == ("warn", 2)


@pytest.mark.parametrize("how", _HOW)
async def test_a_wikilink_to_a_file_that_cannot_be_checked_is_not_called_dangling(env, deny, how):
    config, mem_dir, _other = env
    (mem_dir / "MEMORY.md").write_text("- [Ok](ok.md) [[sub/in]] — a\n", encoding="utf-8")
    deny(mem_dir / "sub", how)

    report = _reports(config, mem_dir)[str(mem_dir.resolve())]

    assert "dangling_wikilink" not in _findings_by_check(report)
    # The patched run also lets the walk see the file, which it then names itself.
    assert "MEMORY.md L1 → [[sub/in]] [PermissionError]" in _unchecked(report)


@_real_denial
async def test_a_denied_memory_dir_is_reported_and_the_other_dir_too(env, deny):
    config, mem_dir, other_dir = env
    await _index_rows(config, mem_dir / "ok.md", mem_dir / "sub" / "in.md")
    deny(mem_dir, "chmod")

    reports = _reports(config, mem_dir, other_dir)

    report = reports[str(mem_dir.resolve())]
    assert report.unreadable
    assert "stale_source" not in _findings_by_check(report)
    root = mem_dir.resolve()
    assert _unchecked(report) == sorted(
        [
            f"{root} (could not be listed, so files in it are not seen) [PermissionError]",
            f"{_resolved(mem_dir / 'ok.md')} [PermissionError]",
            f"{_resolved(mem_dir / 'sub' / 'in.md')} [PermissionError]",
        ]
    )
    assert reports[str(other_dir.resolve())].disk_indexable == 1


@_real_denial
async def test_a_dir_that_can_be_searched_but_not_listed_keeps_its_conclusive_findings(env, deny):
    """Mode 0111: nothing can be listed, and every named path still answers."""
    config, mem_dir, _other = env
    (mem_dir / "MEMORY.md").write_text(_INDEX + "- [Dead](gone.md) — c\n", encoding="utf-8")
    await _index_rows(config, mem_dir / "ok.md", mem_dir / "ghost.md")
    deny(mem_dir, "chmod", mode=0o111)

    report = _reports(config, mem_dir)[str(mem_dir.resolve())]

    by = _findings_by_check(report)
    assert by["stale_source"].items == [norm_path(mem_dir / "ghost.md")]
    assert by["broken_link"].items == ["L3 [missing_target] gone.md"]
    assert "db_extra" not in by  # ok.md is there; it was not seen, which is not "outside the set"
    assert _unchecked(report) == [
        f"{mem_dir.resolve()} (could not be listed, so files in it are not seen) [PermissionError]"
    ]


@_real_denial
async def test_a_store_inside_a_denied_dir_is_reported_as_unavailable(env, deny):
    config, mem_dir, other_dir = env
    config.storage.sqlite_path = mem_dir / "store.db"
    await _index_rows(config, mem_dir / "ok.md")
    deny(mem_dir, "chmod")

    reports = _reports(config, mem_dir, other_dir)

    assert [f.check for f in reports["(database)"].findings] == ["db_unavailable"]
    assert reports[str(other_dir.resolve())].disk_indexable == 1


# ── Buckets that do not move ────────────────────────────────────────


async def test_a_held_source_that_is_missing_stays_held(env):
    config, mem_dir, _other = env
    ghost = mem_dir / "ghost.md"
    await _index_rows(config, ghost, hold=ghost)

    report = _reports(config, mem_dir)[str(mem_dir.resolve())]

    by = _findings_by_check(report)
    assert by["held_source"].items == [norm_path(ghost)]
    assert "1 missing, 0 present" in by["held_source"].summary
    assert "unchecked_path" not in by


@pytest.mark.parametrize("how", _HOW)
async def test_a_held_source_that_cannot_be_checked_is_not_counted_as_held(env, deny, how):
    config, mem_dir, _other = env
    held = mem_dir / "sub" / "in.md"
    await _index_rows(config, held, hold=held)
    deny(mem_dir / "sub", how)

    report = _reports(config, mem_dir)[str(mem_dir.resolve())]

    assert "held_source" not in _findings_by_check(report)
    assert f"{_resolved(held)} [PermissionError]" in _unchecked(report)


@pytest.mark.requires_symlinks
def test_a_missing_dangling_or_looping_target_is_still_missing(tmp_path):
    root = tmp_path / "memory"
    root.mkdir()
    (root / "dangling.md").symlink_to("nowhere.md")
    (root / "loop.md").symlink_to("loop.md")
    (root / "live.md").write_text("x", encoding="utf-8")

    classes = {
        name: mod.classify_link(name, root=root, source_dir=root)
        for name in ("gone.md", "dangling.md", "loop.md", "live.md")
    }

    assert classes == {
        "gone.md": "missing_target",
        "dangling.md": "missing_target",
        "loop.md": "missing_target",
        "live.md": "ok",
    }


# ── --fix ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("how", _HOW)
def test_fix_leaves_a_pointer_whose_target_cannot_be_checked(env, deny, how):
    _config, mem_dir, _other = env
    index = mem_dir / "MEMORY.md"
    index.write_text(
        _INDEX
        + "- [Dead](gone.md) [In](sub/in.md) — mixed\n"
        + "- [Dead](gone.md) [[sub/in]] — wikilink\n",
        encoding="utf-8",
    )
    deny(mem_dir / "sub", how)

    preview = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--json"])
    applied = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply"])

    (entry,) = json.loads(preview.stdout)["files"]
    assert [line["line"] for line in entry["removed"]] == [4]
    assert [line["line"] for line in entry["skipped"]] == [3]
    # The mixed line is a dead link the command declines to remove: exit 1 (ADR-0020).
    assert applied.exit_code == 1, applied.output
    assert index.read_text(encoding="utf-8") == (
        _INDEX + "- [Dead](gone.md) [In](sub/in.md) — mixed\n"
    )


@pytest.mark.parametrize("how", _HOW)
def test_fix_has_nothing_to_do_when_the_only_problem_is_an_unchecked_target(env, deny, how):
    _config, mem_dir, _other = env
    before = (mem_dir / "MEMORY.md").read_bytes()
    deny(mem_dir / "sub", how)

    preview = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--json"])
    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply"])

    assert (json.loads(preview.stdout)["status"], preview.exit_code) == ("clean", 0)
    assert result.exit_code == 0, result.output
    assert (mem_dir / "MEMORY.md").read_bytes() == before


@_real_denial
@pytest.mark.requires_symlinks
@pytest.mark.parametrize("decoy", [None, "loop", "file"])
def test_a_target_behind_a_denied_directory_is_not_resolved_to_another_path(env, deny, decoy):
    """Non-strict resolution drops the denied part and lands on a path that is not there.

    ``alias.md -> locked/jump/../../live.md`` with ``locked/jump -> ../actual/a/b``
    is ``actual/live.md``, which exists. With ``locked`` denied, ``resolve()``
    answers ``<root>/live.md``, which does not. A *decoy* puts something at that
    wrong path: a loop there makes Python 3.12's ``resolve()`` raise, and a file
    there must not pass for the target.
    """
    config, mem_dir, _other = env
    (mem_dir / "actual" / "a" / "b").mkdir(parents=True)
    (mem_dir / "actual" / "live.md").write_text("x", encoding="utf-8")
    (mem_dir / "locked").mkdir()
    (mem_dir / "locked" / "jump").symlink_to("../actual/a/b")
    (mem_dir / "alias.md").symlink_to("locked/jump/../../live.md")
    index = mem_dir / "MEMORY.md"
    index.write_text("- [Alias](alias.md) — a\n- [Dead](gone.md) — d\n", encoding="utf-8")
    assert mod.classify_link("alias.md", root=mem_dir, source_dir=mem_dir) == "ok"
    if decoy == "loop":
        (mem_dir / "live.md").symlink_to("live.md")
    elif decoy == "file":
        (mem_dir / "live.md").write_text("# decoy\n\nbody\n", encoding="utf-8")
    deny(mem_dir / "locked", "chmod")

    assert mod.classify_link("alias.md", root=mem_dir, source_dir=mem_dir) == "unchecked_target"
    report = _reports(config, mem_dir)[str(mem_dir.resolve())]
    by = _findings_by_check(report)
    assert by["broken_link"].items == ["L2 [missing_target] gone.md"]
    assert "MEMORY.md L1 → alias.md [PermissionError]" in _unchecked(report)
    # Orphans are listed by name: ``actual/live.md`` always, and the decoy file
    # as a second one, which no pointer names.
    assert by["index_orphan"].items.count("live.md") == (2 if decoy == "file" else 1)
    preview = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--json"])
    (entry,) = json.loads(preview.stdout)["files"]
    assert [line["line"] for line in entry["removed"]] == [2]
    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply"])

    assert result.exit_code == 0, result.output
    assert index.read_text(encoding="utf-8") == "- [Alias](alias.md) — a\n"


def test_a_parent_step_through_a_missing_or_file_component_keeps_its_answer(tmp_path):
    """``resolve()`` folds ``..`` over what is not a directory; the OS does not. The fold stands."""
    root = tmp_path / "memory"
    root.mkdir()
    (root / "ok.md").write_text("x", encoding="utf-8")

    classes = {
        name: mod.classify_link(name, root=root, source_dir=root)
        for name in ("gone/../ok.md", "ok.md/../ok.md", "gone/../gone.md")
    }

    assert classes == {
        "gone/../ok.md": "ok",
        "ok.md/../ok.md": "ok",
        "gone/../gone.md": "missing_target",
    }


@pytest.mark.parametrize("how", [pytest.param("chmod", marks=_real_denial), "literal"])
def test_a_denial_that_only_the_resolved_path_meets_is_still_a_denial(env, deny, how):
    """The OS stops at the missing ``gone``; ``resolve()`` folds it away and reaches ``sub``."""
    _config, mem_dir, _other = env
    deny(mem_dir / "sub", how)
    if sys.platform != "win32":  # Windows folds the ``..`` before it looks, too
        with pytest.raises(FileNotFoundError):  # the path as written meets no refusal
            os.stat(mem_dir / "gone" / ".." / "sub" / "in.md")

    cls = mod.classify_link("gone/../sub/in.md", root=mem_dir, source_dir=mem_dir)

    assert cls == "unchecked_target"


def test_a_single_path_is_asked_as_the_caller_spelled_it(env, deny, monkeypatch):
    """Resolving first would ask about whatever the denied part resolved to."""
    config, mem_dir, _other = env
    engine = mod._build_discovery_engine(config)
    supplied = mem_dir / "sub" / "in.md"
    deny(mem_dir / "sub", "patched")

    unchecked: list[tuple[Path, str]] = []
    from memtomem.indexing import engine as engine_module

    real_resolve = engine_module.resolve_path
    monkeypatch.setattr(
        engine_module,
        "resolve_path",
        lambda p: mem_dir.resolve() / "ok.md" if p == supplied else real_resolve(p),
    )
    assert engine.discover_indexable_files(supplied, unchecked=unchecked) == []
    assert unchecked == [(supplied, "PermissionError")]


async def test_a_dir_that_could_not_be_listed_is_not_said_to_hold_extra_files(env, monkeypatch):
    """The dir was never walked, so "outside the set" cannot be said of a stored source.

    ``data.unindexed`` is there and answers by name, and no walk would take it:
    with the root listable that is ``db_extra``.
    """
    config, mem_dir, _other = env
    extra = mem_dir / "data.unindexed"
    extra.write_text("x", encoding="utf-8")
    await _index_rows(config, extra)
    readable = _reports(config, mem_dir)[str(mem_dir.resolve())]
    assert _findings_by_check(readable)["db_extra"].items == [norm_path(extra)]
    root = str(mem_dir.resolve())
    real_scandir = os.scandir

    def scandir(path=".", *args):
        if os.fspath(path) == root:
            raise PermissionError(errno.EACCES, "Permission denied", root)
        return real_scandir(path, *args)

    monkeypatch.setattr(os, "scandir", scandir)

    report = _reports(config, mem_dir)[root]

    assert report.unreadable
    assert "db_extra" not in _findings_by_check(report)
    assert _unchecked(report)[0].startswith(f"{root} (")


async def test_a_walk_that_raises_part_way_says_its_files_were_not_all_seen(env, monkeypatch):
    """What came before the error is kept, and nothing is said to be outside the set."""
    config, mem_dir, _other = env
    root = mem_dir.resolve()
    extra = mem_dir / "data.unindexed"
    extra.write_text("x", encoding="utf-8")
    await _index_rows(config, extra)
    real_rglob = Path.rglob

    def rglob(self, pattern, **kwargs):
        if self != root:
            yield from real_rglob(self, pattern, **kwargs)
            return
        yield root / "ok.md"
        raise PermissionError(errno.EACCES, "Permission denied", str(root / "sub"))

    monkeypatch.setattr(Path, "rglob", rglob)

    report = _reports(config, mem_dir)[str(root)]

    assert (report.exists, report.unreadable, report.disk_indexable) == (True, True, 1)
    assert _unchecked(report) == [
        f"{root} (the walk stopped early, so files in it are not seen) [PermissionError]"
    ]
    assert "db_extra" not in _findings_by_check(report)


@pytest.mark.parametrize("how", _HOW)
async def test_a_root_whose_own_stat_is_refused_is_reported_and_not_analysed(
    env, deny, monkeypatch, how
):
    config, mem_dir, other_dir = env
    await _index_rows(config, mem_dir / "ok.md")
    if how == "chmod":
        deny(mem_dir.parent, how)
    else:
        real_stat = os.stat

        def stat(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(mem_dir):
                raise PermissionError(errno.EACCES, "Permission denied", str(mem_dir))
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", stat)

    reports = _reports(config, mem_dir, other_dir)

    report = reports[str(mem_dir)]
    assert (report.unreadable, report.exists, report.disk_indexable) == (True, False, 0)
    assert [f.check for f in report.findings] == ["unchecked_path"]
    assert _unchecked(report) == [f"{mem_dir} (the directory itself) [PermissionError]"]
    assert reports[str(other_dir.resolve())].disk_indexable == 1


async def test_a_dir_spelled_through_a_missing_component_is_the_one_the_walk_reads(env):
    """``resolve()`` folds ``gone/..`` away and the walk follows it, so the dir is there."""
    config, mem_dir, other_dir = env
    spelled = other_dir.parent / "gone" / ".." / other_dir.name
    config.indexing.memory_dirs = [mem_dir, spelled]

    report = _reports(config, mem_dir, spelled)[str(other_dir.resolve())]

    assert (report.exists, report.unreadable, report.disk_indexable) == (True, False, 1)
    assert "unchecked_path" not in _findings_by_check(report)


@pytest.mark.parametrize("how", [pytest.param("chmod", marks=_real_denial), "literal"])
def test_a_dir_only_the_resolved_path_of_which_is_refused_is_not_analysed(env, deny, tmp_path, how):
    """The OS stops at the missing ``gone``; the walk would go on to the refused dir."""
    config, mem_dir, _other = env
    spelled = tmp_path / "gone" / ".." / mem_dir.relative_to(tmp_path)
    config.indexing.memory_dirs = [spelled]
    # Refuse the dir itself: its parent, for a real denial.
    deny(mem_dir.parent, how)

    report = _reports(config, spelled)[str(spelled)]
    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--json"])

    assert (report.unreadable, report.exists, report.disk_indexable) == (True, False, 0)
    assert _unchecked(report) == [f"{spelled} (the directory itself) [PermissionError]"]
    assert result.exit_code == 1
    assert "the directory could not be checked (PermissionError)" in result.output


@_real_denial
@pytest.mark.requires_symlinks
def test_a_configured_dir_behind_a_refused_look_is_not_swapped_for_another(
    tmp_path, monkeypatch, deny
):
    """``memory -> locked/jump/../../other`` is ``actual/other``; unread, it resolves to ``other``.

    The sibling ``other`` is a directory of its own. Its index is not reported
    on under this root's name, and ``--fix --apply`` does not edit it.
    """
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    project = tmp_path / ".claude" / "projects" / "-swapped-proj"
    (project / "actual" / "a" / "b").mkdir(parents=True)
    (project / "locked").mkdir()
    (project / "locked" / "jump").symlink_to("../actual/a/b")
    indexes = []
    for target in (project / "actual" / "other", project / "other"):
        target.mkdir()
        (target / "MEMORY.md").write_text("- [Dead](gone.md) — d\n", encoding="utf-8")
        indexes.append(target / "MEMORY.md")
    memory = project / "memory"
    memory.symlink_to("locked/jump/../../other")
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "doctor.db"
    config.indexing.memory_dirs = [memory]
    monkeypatch.setattr(mod, "_load_config_read_only", lambda: config)
    assert (memory / "MEMORY.md").samefile(indexes[0])
    deny(project / "locked", "chmod")

    report = _reports(config, memory)[str(memory)]
    result = CliRunner().invoke(cli, ["memory", "doctor", "--fix", "--apply", "--json"])

    assert report.path == str(memory)
    assert _unchecked(report) == [f"{memory} (the directory itself) [PermissionError]"]
    payload = json.loads(result.stdout)
    assert (result.exit_code, payload["status"]) == (1, "error")
    (entry,) = payload["files"]
    assert (entry["path"], entry["removed"]) == (str(memory), [])
    assert "PermissionError" in entry["error"]
    assert [index.read_text(encoding="utf-8") for index in indexes] == [
        "- [Dead](gone.md) — d\n"
    ] * 2


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("how", _HOW)
async def test_an_unchecked_entry_is_named_by_the_root_that_owns_it(env, deny, tmp_path, how):
    config, mem_dir, _other = env
    nested = mem_dir / "nested"
    nested.mkdir()
    config.indexing.memory_dirs = [mem_dir, nested]
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "real.md").write_text("x", encoding="utf-8")
    (nested / "lnk.md").symlink_to(vault / "real.md")
    deny(vault, how)

    reports = _reports(config, mem_dir, nested)

    assert "unchecked_path" not in _findings_by_check(reports[str(mem_dir.resolve())])
    assert _unchecked(reports[str(nested.resolve())]) == [
        f"{nested.resolve() / 'lnk.md'} [PermissionError]"
    ]


# ── The engine walk ─────────────────────────────────────────────────


@pytest.mark.requires_symlinks
def test_the_walk_returns_the_same_files_with_and_without_the_collector(env):
    config, mem_dir, _other = env
    (mem_dir / "link.md").symlink_to("ok.md")
    (mem_dir / "dangling.md").symlink_to("nowhere.md")
    (mem_dir / "loop.md").symlink_to("loop.md")
    engine = mod._build_discovery_engine(config)
    root = mem_dir.resolve()

    plain = engine.discover_indexable_files(mem_dir)
    unchecked: list[tuple[Path, str]] = []
    collected = engine.discover_indexable_files(mem_dir, unchecked=unchecked)

    assert plain == collected == [root / "link.md", root / "ok.md", root / "sub" / "in.md"]
    assert unchecked == []
    assert engine.discover_indexable_files(mem_dir / "ok.md", unchecked=unchecked) == [
        root / "ok.md"
    ]
    assert engine.discover_indexable_files(mem_dir / "gone.md", unchecked=unchecked) == []
    assert unchecked == []


@pytest.mark.requires_symlinks
@pytest.mark.parametrize("how", _HOW)
def test_the_walk_names_an_entry_it_could_not_check(env, deny, tmp_path, how):
    config, mem_dir, _other = env
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "real.md").write_text("x", encoding="utf-8")
    (vault / "pic.png").write_text("x", encoding="utf-8")
    (mem_dir / "lnk.md").symlink_to(vault / "real.md")
    (mem_dir / "pic.png").symlink_to(vault / "pic.png")  # no chunker takes it: not named
    engine = mod._build_discovery_engine(config)
    root = mem_dir.resolve()
    deny(vault, how)

    unchecked: list[tuple[Path, str]] = []
    files = engine.discover_indexable_files(mem_dir, unchecked=unchecked)

    assert files == [root / "ok.md", root / "sub" / "in.md"]
    assert unchecked == [(root / "lnk.md", "PermissionError")]
