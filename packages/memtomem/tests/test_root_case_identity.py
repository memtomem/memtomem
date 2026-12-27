"""Configured root spellings follow the filesystem that holds the directories (#2499)."""

from pathlib import Path, PureWindowsPath
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from memtomem.config import IndexingConfig
from memtomem.indexing.dir_stats import (
    IndexRoots,
    _count_files_on_disk,
    _longest_owning_prefix,
    memory_dir_stats,
    remove_sweeps_nothing,
    resolve_owning_memory_dir,
    swept_on_remove,
)
from memtomem.indexing.engine import _build_exclude_spec, _path_is_excluded
from memtomem.indexing.watcher import FileWatcher
from memtomem.storage import sqlite_helpers
from memtomem.storage.sqlite_helpers import norm_dir_prefix, root_relative_path


@pytest.fixture
def roots(tmp_path):
    named = tmp_path / "Vault"
    other = tmp_path / "vault"
    named.mkdir()
    other.mkdir(exist_ok=True)
    return named, other, named.samefile(other)


async def test_owner_and_counts_follow_directory_identity(roots):
    named, other, same = roots
    nested = named / "Notes"
    nested.mkdir()
    (other / "Notes").mkdir(exist_ok=True)
    source = other / "Notes" / "entry.md"
    source.write_text("text", encoding="utf-8")
    # An existing store may contain either spelling even where resolve() now
    # returns the name's on-disk case. Give stats that original spelling.
    storage = AsyncMock()
    storage.get_source_files_with_counts.return_value = [(source, 3, None)]
    configured = [other, named, nested]

    owner = resolve_owning_memory_dir(source, configured)
    assert owner == (nested if same else other)
    rows = await memory_dir_stats(storage, configured, supported_extensions=frozenset({".md"}))
    counts = [(row["chunk_count"], row["file_count"]) for row in rows]
    assert counts == ([(0, 0), (0, 0), (3, 1)] if same else [(3, 1), (0, 0), (0, 0)])

    rows = await memory_dir_stats(storage, [named, other], supported_extensions=frozenset({".md"}))
    assert [(row["chunk_count"], row["file_count"]) for row in rows] == (
        [(3, 1), (3, 1)] if same else [(0, 0), (3, 1)]
    )
    for configured in ([named, other], IndexRoots([named, other])):
        assert str(resolve_owning_memory_dir(source, configured)) == str(named if same else other)

    prefix, survivor = norm_dir_prefix(named), norm_dir_prefix(other)
    assert not swept_on_remove(str(source), str(named), [])
    assert not swept_on_remove(str(source), prefix, [survivor])
    assert remove_sweeps_nothing(prefix, [survivor]) is same


@pytest.mark.parametrize("memo", [False, True])
def test_provider_and_anchored_exclusions_use_the_configured_root(roots, memo):
    named, other, same = roots
    project = Path(".claude/projects/example/memory")
    root = named / project
    root.mkdir(parents=True)
    alternate = other / project
    alternate.mkdir(parents=True, exist_ok=True)
    configured = IndexRoots([root]) if memo else [root]
    spec = _build_exclude_spec(["/draft.md"])
    for filename in ("MEMORY.md", "draft.md", "keep.md"):
        source = alternate / filename
        source.touch()
        assert _path_is_excluded(source, configured, spec) is (same and filename != "keep.md")


@pytest.mark.parametrize("writable_tier", ["memory_dirs", "project_memory_dirs"])
@pytest.mark.parametrize("nested", ["equal", "writable", "read_only"])
def test_config_rejects_overlaps_by_directory_identity(roots, writable_tier, nested):
    named, other, same = roots
    writable = named / "child" if nested == "writable" else named
    read_only = other / "child" if nested == "read_only" else other
    kwargs = {writable_tier: [writable], "read_only_memory_dirs": [read_only]}
    if same:
        with pytest.raises(ValidationError, match="overlaps the writable index root"):
            IndexingConfig(**kwargs)
    else:
        IndexingConfig(**kwargs)


async def test_configured_walk_through_another_spelling(roots, bm25_only_components):
    named, other, same = roots
    comp, _ = bm25_only_components
    engine = comp.index_engine
    engine._config.memory_dirs = [named]
    engine._config.exclude_patterns = ["/draft.md"]
    for name in ("draft.md", "keep.md"):
        (other / name).write_text("text", encoding="utf-8")
    found = engine.discover_indexable_files(other)
    assert [p.name for p in found] == (["keep.md"] if same else [])

    watcher = FileWatcher(engine, engine._config)
    watcher._note_overflow(other / "keep.md")
    assert watcher._rescan_due == ({str(named.resolve()): 1} if same else {})


@pytest.mark.parametrize("captured", [False, True])
def test_auto_namespace_skips_the_root_under_another_spelling(
    roots, bm25_only_components, captured
):
    named, other, same = roots
    comp, _ = bm25_only_components
    engine = comp.index_engine
    engine._config.memory_dirs = [named]
    engine._ns_config.enable_auto_ns = True
    resolved = frozenset({named.resolve()}) if captured else None

    def namespace(path):
        return engine._resolve_namespace_directed(path, None, resolved_roots=resolved)[0]

    assert namespace(named / "note.md") is None
    assert namespace(other / "note.md") == (None if same else other.name)
    assert namespace(other / "topic" / "note.md") == "topic"


@pytest.mark.parametrize("walked_as_configured", [True, False])
def test_a_nested_worktree_is_skipped_under_another_root_spelling(
    roots, bm25_only_components, walked_as_configured
):
    """Git recorded the checkout under one spelling; the root is configured under the other."""
    named, other, same = roots
    checkout = other / "wt"
    admin = other / ".git" / "worktrees" / "wt"
    checkout.mkdir()
    admin.mkdir(parents=True)
    (checkout / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{checkout / '.git'}\n", encoding="utf-8")
    for directory in (named, other, checkout):
        (directory / "note.md").write_text("text", encoding="utf-8")
    comp, _ = bm25_only_components
    engine = comp.index_engine
    engine._config.memory_dirs = [named]

    walked = named if walked_as_configured else other
    found = engine.discover_indexable_files(walked)
    assert found == ([walked / "note.md"] if same or walked_as_configured else [])


def test_unicode_alias_keeps_the_original_suffix(tmp_path):
    named, other = tmp_path / "Straße", tmp_path / "STRASSE"
    named.mkdir()
    other.mkdir(exist_ok=True)
    target = other / "Missing.md"
    expected = target.name if named.samefile(other) else None
    assert root_relative_path(str(target), norm_dir_prefix(named)) == expected


@pytest.mark.requires_symlinks
def test_a_stored_case_spelling_that_became_a_link_does_not_change_owners(roots):
    named, other, same = roots
    if same:
        pytest.skip("creating a separate symlink requires distinct entries")
    other.rmdir()
    other.symlink_to(named, target_is_directory=True)
    nested = named / "child"
    nested.mkdir()
    key = str(other / "child" / "old.md")
    prefix = norm_dir_prefix(nested)
    assert root_relative_path(key, prefix) is None
    assert _longest_owning_prefix(key, [prefix]) is None
    assert resolve_owning_memory_dir(Path(key), [nested], resolved=True) is None
    assert not swept_on_remove(key, prefix, [])
    # Nor does it protect the row when the spelling it was stored under goes.
    assert swept_on_remove(key, str(other), [prefix])


@pytest.mark.parametrize(
    "other_id, owned, swept", [((1, 2), True, False), ((1, 3), False, True), (None, False, False)]
)
def test_unverified_survivor_keeps_a_missing_source(tmp_path, monkeypatch, other_id, owned, swept):
    removed = tmp_path / "vault"
    survivor, spelled = removed / "NOTES", removed / "Notes"
    key = str(spelled / "missing.md")
    identities = {str(survivor): other_id, str(spelled): (1, 2)}
    # Looking up an unlisted path (including the missing leaf) fails this test.
    monkeypatch.setattr(sqlite_helpers, "_source_identity", identities.__getitem__)
    assert (root_relative_path(key, str(survivor)) == "missing.md") is owned
    assert swept_on_remove(key, str(removed), [str(survivor)]) is swept
    assert not swept_on_remove(key, str(survivor), [])


@pytest.mark.usefixtures("folds_unicode_forms")
@pytest.mark.parametrize(
    "original, stored, removed",
    [
        ("Notes", "Notes", "notes"),
        ("Notes/cafe\u0301", "Notes/café", "notes/café"),
        ("\u212a/Notes", "K/Notes", "K/notes"),
    ],
)
def test_only_a_literal_prefix_can_sweep_a_stored_key(original, stored, removed, monkeypatch):
    key = sqlite_helpers.fold_path_form(str(Path(original) / "a.md"))
    assert key == str(Path(stored) / "a.md")
    monkeypatch.setattr(sqlite_helpers, "_source_identity", lambda path: (1, 2))
    alias = str(Path(removed))
    assert root_relative_path(key, alias) == "a.md"
    assert not swept_on_remove(key, alias, [])
    assert swept_on_remove(key, str(Path(stored)), [])


def test_disk_count_reuses_directory_identities_for_the_whole_walk(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    root, alias = base / "Notes", base / "notes"
    root.mkdir()
    for i in range(5):
        (root / f"{i}.md").touch()
    calls = []

    def identity(path):
        calls.append(path)
        return (1, 2)

    monkeypatch.setattr(sqlite_helpers, "_source_identity", identity)
    # Supply the alternate prefix even where resolve() canonicalizes case.
    assert _count_files_on_disk(root, frozenset({".md"}), [alias], root_prefixes=[str(alias)]) == 5
    assert sorted(calls) == sorted([str(root), str(alias)])


def test_verified_aliases_use_registration_order_on_every_host(tmp_path, monkeypatch):
    named, alias = str(tmp_path / "Vault"), str(tmp_path / "vault")
    identities = {named: (1, 1), alias: (1, 1)}
    monkeypatch.setattr(sqlite_helpers, "_source_identity", lambda p: identities[str(p)])
    key = str(tmp_path / "vault" / "missing.md")
    for first, second in [(alias, named), (named, alias)]:
        assert _longest_owning_prefix(key, [first, second]) == first


def test_listing_checks_only_candidate_ancestors_once_per_operation(tmp_path, monkeypatch):
    named, alias = tmp_path / "Users", tmp_path / "users"
    roots = [str(named / f"자료{i}") for i in range(30)]
    calls = []

    def identity(path):
        calls.append(path)
        return (1, 2)

    monkeypatch.setattr(sqlite_helpers, "_source_identity", identity)
    for _ in range(2):
        calls.clear()
        memo = sqlite_helpers.RootMatchCache()
        key = str(alias / "자료29" / "노트.md")
        assert _longest_owning_prefix(key, roots[:-1], memo=memo) is None
        assert calls == []
        for i in range(300):
            key = str(alias / "자료29" / f"노트{i}.md")
            assert _longest_owning_prefix(key, roots, memo=memo) == roots[-1]
        assert calls == [str(named), str(alias)]


async def test_overflow_rescans_and_replays_two_case_sensitive_windows_roots(monkeypatch):
    roots = [PureWindowsPath("Vault"), PureWindowsPath("vault")]
    assert roots[0] == roots[1]  # Path-keyed queues would coalesce these.
    watcher = FileWatcher(AsyncMock(), IndexingConfig())
    monkeypatch.setattr(watcher, "_configured_roots", lambda: roots)
    ids = {"Vault": (1, 1), "vault": (1, 2)}
    monkeypatch.setattr(sqlite_helpers, "_source_identity", ids.__getitem__)
    walk = AsyncMock(return_value=None)
    reindex = AsyncMock(side_effect=lambda path, current: path)  # both request a retry
    monkeypatch.setattr(watcher, "_rescan_root", walk)
    monkeypatch.setattr(watcher, "_reindex", reindex)

    events = [Path(str(root)) / "note.md" for root in roots]
    for event in events:
        watcher._note_overflow(event)
    pending = set()
    await watcher._rescan_overflowed_roots(pending)
    retry = await watcher._flush_batch(pending)

    assert [str(call.args[0]) for call in walk.await_args_list] == ["Vault", "vault"]
    expected = {str(event) for event in events}
    assert {str(call.args[0]) for call in reindex.await_args_list} == expected
    assert retry == expected
