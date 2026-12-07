"""Configured root spellings follow the filesystem that holds the directories (#2499)."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from memtomem.config import IndexingConfig
from memtomem.indexing.dir_stats import (
    IndexRoots,
    memory_dir_stats,
    remove_sweeps_nothing,
    resolve_owning_memory_dir,
    swept_on_remove,
)
from memtomem.indexing.engine import _build_exclude_spec, _path_is_excluded
from memtomem.indexing.watcher import FileWatcher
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
    assert swept_on_remove(str(source), prefix, []) is same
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
    assert watcher._rescan_due == ({named.resolve(): 1} if same else {})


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
    assert not swept_on_remove(key, norm_dir_prefix(nested), [])
