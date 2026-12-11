"""Parity tests for os.scandir()-based _count_files_on_disk vs rglob semantics."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path

import pytest

from memtomem.indexing import dir_stats
from memtomem.indexing.dir_stats import _count_files_on_disk

EXTS = frozenset({".md", ".txt"})


def test_nfd_korean_filenames_counted_under_root(tmp_path: Path) -> None:
    root = tmp_path / unicodedata.normalize("NFD", "내 드라이브")
    root.mkdir()
    (root / unicodedata.normalize("NFD", "한글메모.md")).write_text("hi", encoding="utf-8")
    (root / "ignore.bin").write_text("x", encoding="utf-8")
    assert _count_files_on_disk(root, EXTS, [root]) == 1


@pytest.mark.requires_symlinks
def test_symlinked_root_and_tmp_root_match_own_prefix(tmp_path: Path) -> None:
    real_root = tmp_path / "real_notes"
    real_root.mkdir()
    (real_root / "a.md").write_text("a", encoding="utf-8")
    sub = real_root / "nested"
    sub.mkdir()
    (sub / "b.txt").write_text("b", encoding="utf-8")

    link_root = tmp_path / "link_notes"
    link_root.symlink_to(real_root, target_is_directory=True)
    assert _count_files_on_disk(link_root, EXTS, [link_root]) == 2

    # Explicitly exercise /tmp on POSIX (macOS /tmp -> /private/tmp)
    if sys.platform != "win32" and Path("/tmp").exists():
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="m2m_scandir_") as raw_dir:
            raw_root = Path(raw_dir)
            (raw_root / "one.md").write_text("1", encoding="utf-8")
            assert _count_files_on_disk(raw_root, EXTS, [raw_root]) == 1


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod 000 permission test requires non-root POSIX",
)
def test_unreadable_subdir_matches_rglob_parity(tmp_path: Path) -> None:
    root = tmp_path / "root"
    good = root / "good"
    locked = root / "locked"
    good.mkdir(parents=True)
    locked.mkdir(parents=True)
    (good / "keep.md").write_text("ok", encoding="utf-8")
    (locked / "secret.md").write_text("no", encoding="utf-8")
    locked.chmod(0o000)
    try:
        rglob_count = sum(1 for fp in root.rglob("*") if fp.is_file() and fp.suffix in EXTS)
        assert _count_files_on_disk(root, EXTS, [root]) == rglob_count == 1
    finally:
        locked.chmod(0o755)


def test_under_nested_worktree_oserror_zeroes_whole_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    bad = root / "bad.md"
    good = root / "good.md"
    bad.write_text("bad", encoding="utf-8")
    good.write_text("good", encoding="utf-8")

    orig = dir_stats._under_nested_worktree

    def _flaky(fp: Path, *args, **kwargs) -> bool:
        if fp.name == "bad.md":
            raise OSError("transient stat error")
        return orig(fp, *args, **kwargs)

    monkeypatch.setattr(dir_stats, "_under_nested_worktree", _flaky)
    assert _count_files_on_disk(root, EXTS, [root]) == 0


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod permission tests require non-root POSIX",
)
def test_r_only_subdir_zeroes_count_matching_rglob(tmp_path: Path) -> None:
    """In an ``r--`` (0o444) directory, ``scandir`` yields entries but ``stat``
    raises ``PermissionError`` — matching ``rglob`` + ``Path.is_file()`` (#2964)."""
    root = tmp_path / "root"
    rx = root / "rx"
    rx.mkdir(parents=True)
    (root / "a.md").write_text("a", encoding="utf-8")
    (rx / "b.md").write_text("b", encoding="utf-8")
    rx.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            for fp in root.rglob("*"):
                fp.is_file()
        assert _count_files_on_disk(root, EXTS, [root]) == 0
    finally:
        rx.chmod(0o755)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="chmod permission tests require non-root POSIX",
)
def test_r_only_subdir_containing_only_nested_dir_zeroes_count(tmp_path: Path) -> None:
    """When an ``r--`` (0o444) directory holds only a subdirectory (no files),
    ``stat`` on that subdirectory entry still raises ``PermissionError`` before
    descent — matching ``rglob`` + ``Path.is_file()`` (#2964)."""
    root = tmp_path / "root"
    sub = root / "ro" / "sub"
    sub.mkdir(parents=True)
    (root / "good.md").write_text("good", encoding="utf-8")
    (sub / "x.md").write_text("x", encoding="utf-8")
    ro = root / "ro"
    ro.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            for fp in root.rglob("*"):
                fp.is_file()
        assert _count_files_on_disk(root, EXTS, [root]) == 0
    finally:
        ro.chmod(0o755)


@pytest.mark.requires_symlinks
def test_broken_symlink_is_skipped_without_zeroing_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "good.md").write_text("ok", encoding="utf-8")
    (root / "dangling.md").symlink_to(tmp_path / "does-not-exist.md")
    assert _count_files_on_disk(root, EXTS, [root]) == 1


@pytest.mark.requires_symlinks
def test_symlinked_subdir_not_descended_and_file_symlink_ownership(tmp_path: Path) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    ext_dir = tmp_path / "ext_dir"
    root_a.mkdir()
    root_b.mkdir()
    ext_dir.mkdir()

    (root_a / "local.md").write_text("a", encoding="utf-8")
    (root_b / "other.md").write_text("b", encoding="utf-8")
    (ext_dir / "hidden.md").write_text("e", encoding="utf-8")

    # Symlinked subdir inside root_a -> must NOT be descended (matches rglob)
    (root_a / "linked_sub").symlink_to(ext_dir, target_is_directory=True)
    # File symlink inside root_a pointing to a file in root_b -> owned by root_b, not root_a
    (root_a / "cross_root.md").symlink_to(root_b / "other.md")
    # File symlink inside root_a pointing to another file in root_a -> counts
    (root_a / "same_root.md").symlink_to(root_a / "local.md")

    assert _count_files_on_disk(root_a, EXTS, [root_a, root_b]) == 2
    assert _count_files_on_disk(root_b, EXTS, [root_a, root_b]) == 1


def test_nested_memory_dirs_longest_prefix_and_git_worktree_excluded(tmp_path: Path) -> None:
    outer = tmp_path / "outer"
    inner = outer / "inner"
    outer.mkdir()
    inner.mkdir()
    (outer / "top.md").write_text("top", encoding="utf-8")
    (inner / "child.md").write_text("child", encoding="utf-8")

    # Simulated dangling nested worktree under outer -> excluded from outer
    wt = outer / "wt_copy"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: /nonexistent/repo/.git/worktrees/wt_copy\n", encoding="utf-8")
    (wt / "dup.md").write_text("dup", encoding="utf-8")

    assert _count_files_on_disk(outer, EXTS, [outer, inner]) == 1
    assert _count_files_on_disk(inner, EXTS, [outer, inner]) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junction parity test")
def test_windows_junction_matches_rglob_discovery(tmp_path: Path) -> None:
    root = tmp_path / "root"
    inner = root / "inner"
    external = tmp_path / "external"
    inner.mkdir(parents=True)
    external.mkdir()
    (root / "a.md").write_text("a", encoding="utf-8")
    (inner / "in.md").write_text("in", encoding="utf-8")
    (external / "ext.md").write_text("ext", encoding="utf-8")

    # External junction target resolves outside root -> excluded by ownership check
    junc_ext = root / "junc_ext"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_ext), str(external)], check=True)
    assert _count_files_on_disk(root, EXTS, [root]) == 2

    # Internal junction target resolves inside root -> descended and counted
    junc_in = root / "junc_in"
    subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_in), str(inner)], check=True)
    assert _count_files_on_disk(root, EXTS, [root]) == 3
