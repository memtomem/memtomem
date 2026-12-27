"""Tests for the IndexEngine: discovery, namespace, merging, overlap, and full indexing flow."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from memtomem.config import NamespaceConfig, NamespacePolicyRule
from memtomem.context import _atomic as atomic_mod
from memtomem.errors import RetryableError
from memtomem.indexing import engine as engine_mod
from memtomem.indexing.engine import (
    IndexEngine,
    PrivacyRejection,
    _build_exclude_spec,
    _merge_short_chunks,
    _add_overlap,
    _estimate_tokens,
    _path_is_excluded,
    _resolve_embed_limit,
    _FILE_CONCURRENCY,
)
from memtomem.models import Chunk, ChunkMetadata
from .helpers import set_home


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_chunk_with(
    content: str,
    source: str = "test.md",
    heading: tuple[str, ...] = (),
    namespace: str = "default",
) -> Chunk:
    return Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=Path(source),
            heading_hierarchy=heading,
            namespace=namespace,
        ),
    )


# ===========================================================================
# 0. _path_is_excluded — provider index-file conventions
# ===========================================================================


def _under_two(chunk) -> bool:
    """True when the chunk sits under the ``## two`` heading of the collapse fixture."""
    return any("two" in heading for heading in chunk.metadata.heading_hierarchy)


class TestUserExcludeSpecCache:
    """The compiled ``exclude_patterns`` spec is reused, and rebuilt on change."""

    @staticmethod
    def _engine(root: Path) -> IndexEngine:
        from memtomem.config import IndexingConfig

        # ``__new__`` without ``__init__``, as several tests build engines:
        # the cache must not depend on a constructor having run.
        engine = IndexEngine.__new__(IndexEngine)
        engine._config = IndexingConfig(memory_dirs=[root])
        return engine

    def test_spec_is_reused_while_the_patterns_are_unchanged(self, tmp_path):
        engine = self._engine(tmp_path)
        assert engine._get_user_exclude_spec() is engine._get_user_exclude_spec()

    def test_patterns_edited_in_place_are_picked_up(self, tmp_path):
        engine = self._engine(tmp_path)
        draft = tmp_path / "draft.md"
        assert not engine.is_excluded(draft)
        engine._config.exclude_patterns.append("draft.md")
        assert engine.is_excluded(draft)
        engine._config.exclude_patterns.clear()
        assert not engine.is_excluded(draft)

    def test_patterns_replaced_are_picked_up(self, tmp_path):
        engine = self._engine(tmp_path)
        draft = tmp_path / "draft.md"
        assert not engine.is_excluded(draft)
        engine._config.exclude_patterns = ["*.md"]
        assert engine.is_excluded(draft)


class TestPathIsExcludedProviderConventions:
    """The single exclude funnel for ``_discover_files``, ``_index_file``,
    and ``mm purge`` must honor provider index-file conventions.

    Regression for the drift where the general engine walk (and watcher)
    indexed a ``claude-memory`` dir's ``MEMORY.md`` — a pointer-only TOC —
    while ``mm ingest claude-memory`` skipped it, so the index file surfaced
    as a high-score duplicate on every query. The convention is now sourced
    from ``config._PROVIDER_INDEX_CONVENTIONS`` and enforced here, on the
    path every indexing caller funnels through.
    """

    def test_claude_memory_index_and_meta_excluded(self, tmp_path):
        root = tmp_path / ".claude" / "projects" / "slug" / "memory"
        root.mkdir(parents=True)
        spec = _build_exclude_spec([])
        assert _path_is_excluded(root / "MEMORY.md", [root], spec)
        assert _path_is_excluded(root / "README.md", [root], spec)
        assert not _path_is_excluded(root / "feedback_x.md", [root], spec)

    def test_user_dir_memory_md_is_kept(self, tmp_path):
        """``MEMORY.md`` in a plain user dir is real content — convention is
        provider-scoped, not a global filename ban."""
        root = tmp_path / "notes"
        root.mkdir()
        spec = _build_exclude_spec([])
        assert not _path_is_excluded(root / "MEMORY.md", [root], spec)

    def test_codex_readme_excluded(self, tmp_path):
        root = tmp_path / ".codex" / "memories"
        root.mkdir(parents=True)
        spec = _build_exclude_spec([])
        assert _path_is_excluded(root / "README.md", [root], spec)
        assert not _path_is_excluded(root / "rollout.md", [root], spec)

    def test_nested_root_uses_most_specific_convention(self, tmp_path):
        """Nested configured roots resolve by longest prefix: a plain subdir
        explicitly configured as its own root keeps its files, rather than
        inheriting the parent provider root's exclude set."""
        codex_root = tmp_path / ".codex" / "memories"
        nested = codex_root / "project-docs"  # own (user-category) root under Codex
        nested.mkdir(parents=True)
        spec = _build_exclude_spec([])
        roots = [codex_root, nested]
        # Owned by the deeper `nested` (user) root → README kept.
        assert not _path_is_excluded(nested / "README.md", roots, spec)
        # Owned directly by the Codex root → still excluded.
        assert _path_is_excluded(codex_root / "README.md", roots, spec)


# ===========================================================================
# 1. _discover_files
# ===========================================================================


class TestDiscoverFiles:
    """Tests for IndexEngine._discover_files."""

    async def test_finds_supported_extensions(self, components, memory_dir):
        """Should discover .md, .json, .py files but not .txt."""
        (memory_dir / "notes.md").write_text("# Notes", encoding="utf-8")
        (memory_dir / "data.json").write_text('{"key": "val"}', encoding="utf-8")
        (memory_dir / "script.py").write_text("print('hello')", encoding="utf-8")
        (memory_dir / "readme.txt").write_text("ignored", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)

        names = {f.name for f in files}
        assert "notes.md" in names
        assert "data.json" in names
        assert "script.py" in names
        assert "readme.txt" not in names

    async def test_recursive_finds_nested(self, components, memory_dir):
        """Recursive mode should find files in subdirectories."""
        sub = memory_dir / "sub" / "deep"
        sub.mkdir(parents=True)
        (sub / "nested.md").write_text("# Nested", encoding="utf-8")
        (memory_dir / "top.md").write_text("# Top", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)

        names = {f.name for f in files}
        assert "top.md" in names
        assert "nested.md" in names

    async def test_non_recursive_only_top_level(self, components, memory_dir):
        """Non-recursive mode should only find top-level files."""
        sub = memory_dir / "subdir"
        sub.mkdir()
        (sub / "deep.md").write_text("# Deep", encoding="utf-8")
        (memory_dir / "surface.md").write_text("# Surface", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=False)

        names = {f.name for f in files}
        assert "surface.md" in names
        assert "deep.md" not in names

    async def test_excludes_git_and_node_modules(self, components, memory_dir):
        """Should skip .git/ and node_modules/ directories."""
        git_dir = memory_dir / ".git"
        git_dir.mkdir()
        (git_dir / "config.md").write_text("# Git config", encoding="utf-8")

        nm_dir = memory_dir / "node_modules"
        nm_dir.mkdir()
        (nm_dir / "package.json").write_text('{"name": "pkg"}', encoding="utf-8")

        pycache = memory_dir / "__pycache__"
        pycache.mkdir()
        (pycache / "cached.py").write_text("# cached", encoding="utf-8")

        (memory_dir / "real.md").write_text("# Real", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)

        names = {f.name for f in files}
        assert "real.md" in names
        assert "config.md" not in names
        assert "package.json" not in names
        assert "cached.py" not in names

    async def test_excludes_egg_info_suffix(self, components, memory_dir):
        """Directories ending with .egg-info should be excluded."""
        egg = memory_dir / "mypackage.egg-info"
        egg.mkdir()
        (egg / "PKG-INFO.md").write_text("# Info", encoding="utf-8")
        (memory_dir / "keep.md").write_text("# Keep", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)

        names = {f.name for f in files}
        assert "keep.md" in names
        assert "PKG-INFO.md" not in names

    async def test_returns_sorted_paths(self, components, memory_dir):
        """Discovered files should be sorted by path."""
        (memory_dir / "b.md").write_text("B", encoding="utf-8")
        (memory_dir / "a.md").write_text("A", encoding="utf-8")
        (memory_dir / "c.md").write_text("C", encoding="utf-8")

        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)

        names = [f.name for f in files]
        assert names == sorted(names)

    async def test_empty_directory(self, components, memory_dir):
        """Empty directory returns empty list."""
        engine = components.index_engine
        files = engine._discover_files(memory_dir, recursive=True)
        assert files == []


# ===========================================================================
# 1b. exclude_patterns (built-in denylist + user-configurable patterns)
# ===========================================================================


class TestExcludePatterns:
    """Tests for built-in _BUILTIN_EXCLUDE_SPEC + user exclude_patterns."""

    async def test_builtin_secret_pattern_blocks_oauth_creds(self, components, memory_dir):
        """Files matching built-in secret patterns are never indexed."""
        (memory_dir / "oauth_creds.json").write_text('{"token": "x"}')
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "oauth_creds.json" not in names

    async def test_builtin_noise_pattern_blocks_claude_meta(self, components, memory_dir):
        """Claude Code subagent .meta.json files are treated as noise."""
        sub = memory_dir / ".claude" / "projects" / "abc" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-x.meta.json").write_text('{"id": "x"}')
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "agent-x.meta.json" not in names

    async def test_user_pattern_excludes_file(self, components, memory_dir):
        """User exclude_patterns are respected for positive matches."""
        (memory_dir / "draft.md").write_text("# Draft")
        (memory_dir / "final.md").write_text("# Final")

        engine = components.index_engine
        engine._config.exclude_patterns = ["**/draft.md"]

        files = engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "final.md" in names
        assert "draft.md" not in names

    async def test_user_negation_restores_file(self, components, memory_dir):
        """User can negate their own earlier pattern with '!'."""
        (memory_dir / "draft.md").write_text("# Draft")
        (memory_dir / "important-draft.md").write_text("# Important")

        engine = components.index_engine
        engine._config.exclude_patterns = ["**/*draft*.md", "!**/important-draft.md"]

        files = engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "important-draft.md" in names
        assert "draft.md" not in names

    async def test_user_negation_cannot_override_builtin_secret(self, components, memory_dir):
        """SECURITY REGRESSION: user '!' patterns cannot unset built-in secret denylist.

        Built-in and user specs are evaluated independently; a file is excluded
        if either matches. User negation affects only the user spec.
        """
        (memory_dir / "oauth_creds.json").write_text('{"token": "x"}')

        engine = components.index_engine
        engine._config.exclude_patterns = ["!**/oauth_creds.json"]

        files = engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "oauth_creds.json" not in names

    async def test_case_insensitive_matching(self, components, memory_dir):
        """Built-in patterns match regardless of filesystem case."""
        (memory_dir / "OAuth_Creds.JSON").write_text('{"token": "x"}')
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "OAuth_Creds.JSON" not in names

    async def test_aws_directory_excluded(self, components, memory_dir):
        """Directory-level secret stores (.aws) are never traversed."""
        aws = memory_dir / ".aws"
        aws.mkdir()
        (aws / "config.toml").write_text("[profile]")
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "config.toml" not in names

    async def test_builtin_blocks_subagent_meta_when_root_is_claude_projects(
        self, components, memory_dir
    ):
        """REGRESSION: when ``~/.claude/projects`` itself is the memory_dir root,
        the rel path drops the ``.claude/`` token. The built-in noise pattern
        must still match — either via the ``**/subagents/*.meta.json`` rel form
        or via the absolute-path key. Previously these files were silently
        indexed because only the rel path was checked against the
        ``.claude/``-prefixed pattern.
        """
        sub = memory_dir / "abc123-uuid" / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-x.meta.json").write_text('{"agentType": "Explore"}')
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "agent-x.meta.json" not in names

    async def test_builtin_blocks_oauth_at_memory_dir_root(self, components, memory_dir):
        """REGRESSION: a credential file sitting directly at the memory_dir root
        must still be caught. Previously this depended on pathspec matching
        ``**/oauth_creds.json`` against a zero-directory rel key (``oauth_creds.json``);
        the absolute-path key path closes that gap.
        """
        (memory_dir / "oauth_creds.json").write_text('{"token": "x"}')
        (memory_dir / "keep.md").write_text("# Keep")

        files = components.index_engine._discover_files(memory_dir, recursive=True)
        names = {f.name for f in files}
        assert "keep.md" in names
        assert "oauth_creds.json" not in names

    async def test_index_file_entry_point_blocks_excluded(self, components, memory_dir):
        """REGRESSION: ``index_file`` is the file-watcher entry point and was
        previously bypassing exclude checks entirely (only ``_discover_files``
        was guarded). A watcher event for an OAuth credential file would have
        indexed it. The fix applies the same exclude policy at this entry
        point — the call returns ``total_files=0`` without touching storage.
        """
        creds_path = memory_dir / "oauth_creds.json"
        creds_path.write_text('{"token": "secret"}')

        stats = await components.index_engine.index_file(creds_path)

        assert stats.total_files == 0
        assert stats.total_chunks == 0
        assert stats.indexed_chunks == 0

    async def test_index_path_stream_single_file_blocks_excluded(self, components, memory_dir):
        """REGRESSION: ``index_path_stream`` has a single-file branch that
        skips ``_discover_files``. Exposed via the Web UI
        ``GET /api/index/stream?path=...`` endpoint. That branch now drops an
        excluded file before ``_index_file`` is reached (#2483); a chunker spy
        proves the file is never parsed, so ``stored==0`` alone is not relied
        on (NoopEmbedder's sqlite-vec insert can roll back and mask a bypass).
        """
        creds_path = memory_dir / "oauth_creds.json"
        creds_path.write_text('{"token": "secret"}')

        engine = components.index_engine
        chunker_calls: list[Path] = []
        orig = engine._registry.chunk_file

        def spy(fp: Path, content: str):
            chunker_calls.append(fp)
            return orig(fp, content)

        engine._registry.chunk_file = spy  # type: ignore[method-assign]
        try:
            events = [ev async for ev in engine.index_path_stream(creds_path, recursive=False)]
        finally:
            engine._registry.chunk_file = orig  # type: ignore[method-assign]

        assert all("oauth_creds" not in str(c) for c in chunker_calls)
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["indexed_chunks"] == 0
        assert complete["total_chunks"] == 0

    async def test_index_path_stream_dir_still_filters_excluded(self, components, memory_dir):
        """REGRESSION: the directory-walk path of ``index_path_stream``
        still funnels filtered files through ``_index_file``. Ensure
        legitimate files are indexed while the excluded sibling is skipped.
        """
        (memory_dir / "oauth_creds.json").write_text('{"token": "x"}')
        (memory_dir / "notes.md").write_text("# Keep\n\nContent to index.")

        engine = components.index_engine
        chunker_calls: list[str] = []
        orig = engine._registry.chunk_file

        def spy(fp: Path, content: str):
            chunker_calls.append(fp.name)
            return orig(fp, content)

        engine._registry.chunk_file = spy  # type: ignore[method-assign]
        try:
            events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        finally:
            engine._registry.chunk_file = orig  # type: ignore[method-assign]

        assert "oauth_creds.json" not in chunker_calls
        assert "notes.md" in chunker_calls
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["indexed_chunks"] >= 1

    async def test_index_path_stream_namespace_propagates(self, components, memory_dir):
        """``index_path_stream`` must accept ``namespace`` and apply it to all
        indexed chunks — same contract as ``index_path``. Issue #590: the
        streaming endpoint previously dropped this argument silently, so
        Web UI / CLI / MCP callers that streamed an index ignored the user's
        namespace selection.
        """
        notes = memory_dir / "notes.md"
        notes.write_text("# Heading\n\nBody to index for namespace check.")

        engine = components.index_engine
        events = [
            ev
            async for ev in engine.index_path_stream(memory_dir, recursive=True, namespace="ns590")
        ]
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["indexed_chunks"] >= 1

        chunks = await components.storage.list_chunks_by_source(notes)
        assert chunks, "expected indexed chunks for notes.md"
        assert all(c.metadata.namespace == "ns590" for c in chunks)

    async def test_index_path_stream_complete_errors_no_silent_drop(self, components, memory_dir):
        """Per-file ``_index_file`` errors must surface in the ``complete``
        event's ``errors`` field. Issue #590 regression guard: previously the
        stream loop summed only chunk counters and silently dropped any
        ``result["errors"]``, so partial-failure runs (binary file, file too
        large, embedding failure on a subset) appeared successful.

        Uses a binary file (engine.py:621-628 path) as the cleanest
        deterministic per-file error trigger — ``_index_file`` returns
        ``errors=[f"{name}: binary file detected, skipping"]`` without raising.
        """
        binary = memory_dir / "blob.md"
        # NUL byte in the first 8 KiB → ``_index_file`` short-circuits with a
        # binary-detected error entry rather than chunking + embedding.
        binary.write_bytes(b"# Title\n\nbody\x00more body\n")

        engine = components.index_engine
        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        complete = next(e for e in events if e.get("type") == "complete")

        assert complete["errors"], (
            "complete.errors must be non-empty when a file fails — silent "
            "drop is a contract violation (#590)"
        )
        assert any("blob.md" in err for err in complete["errors"])

    async def test_index_path_stream_emits_discovery_first(self, components, memory_dir):
        """Issue #743: ``index_path_stream`` emits a ``discovery`` event with
        ``files_total`` BEFORE any ``progress`` / ``chunk_progress`` /
        ``complete`` event so CLI helpers can size their progress bar without
        a duplicate ``rglob`` walk. Pinned ordering: discovery is the first
        non-empty event whenever ``files_total > 0``.
        """
        # Two files, one excluded by the binary-detection branch — discovery
        # counts what ``_discover_files`` returns (post-extension filter,
        # pre-binary check), so this should report 2.
        (memory_dir / "a.md").write_text("# a\n\nbody a")
        (memory_dir / "b.md").write_text("# b\n\nbody b")

        engine = components.index_engine
        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]

        assert events, "expected at least one event"
        assert events[0]["type"] == "discovery", (
            f"first event must be discovery, got {events[0]['type']}"
        )
        assert events[0]["files_total"] == 2

    async def test_index_path_stream_discovery_for_non_md_corpus(self, components, memory_dir):
        """Discovery should reflect the engine's own extension filter, not the
        ``.md``-only count that the wizard's ``_collect_seed_scale`` uses.
        Regression for #743 — ``mm index ./src/`` (Python project) silently
        rendered a length-0 bar because the helper pre-computed via
        ``_collect_seed_scale``. Engine discovery covers all supported
        extensions.
        """
        (memory_dir / "module.py").write_text("def f():\n    return 1\n")
        (memory_dir / "notes.md").write_text("# n\n\nbody")

        engine = components.index_engine
        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]

        discovery = next(e for e in events if e["type"] == "discovery")
        # Both files counted — the .md-only filter would have undercounted by 1.
        assert discovery["files_total"] == 2

    async def test_index_path_stream_no_discovery_for_invalid_path(self, components, memory_dir):
        """When the path doesn't resolve to a file or directory the stream
        shortcuts to a single ``complete`` event and skips ``discovery`` —
        consumers should not see a discovery=0 event followed by complete=0
        for nonexistent paths (would falsely create a 0-length bar).
        """
        engine = components.index_engine
        events = [ev async for ev in engine.index_path_stream(memory_dir / "nope", recursive=False)]

        assert all(e["type"] != "discovery" for e in events), (
            "discovery must be skipped for nonexistent paths"
        )
        assert events[-1]["type"] == "complete"
        assert events[-1]["total_files"] == 0
        assert events[-1]["applied_namespaces"] == []


# ===========================================================================
# 1.a.2 Per-chunk progress: chunk_progress events + threshold gate
# ===========================================================================


class _FakeProgressEmbedder:
    """Fires ``on_progress`` at 25/50/75/100% milestones — driven enough
    to exercise stream forwarding without leaning on a real backend."""

    def __init__(self, dim: int = 4) -> None:
        self._dim = dim

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def model_name(self) -> str:
        return "fake-progress"

    async def embed_texts(self, texts, *, on_progress=None):
        n = len(texts)
        if on_progress is not None and n >= 4:
            for ratio in (0.25, 0.5, 0.75, 1.0):
                on_progress(max(1, int(n * ratio)), n)
        return [[0.0] * self._dim for _ in texts]

    async def embed_query(self, query: str):
        return [0.0] * self._dim

    async def close(self) -> None:
        pass


def _many_chunk_md(num_headings: int = 30) -> str:
    """Build a markdown body that reliably produces many chunks.

    Each H1 gets a body well above the chunker's ``min_chunk_tokens`` so
    the post-merge pass doesn't collapse them. Used by chunk_progress
    tests where a low-but-non-trivial chunk count is the only fixture
    invariant we care about.
    """
    body = " ".join(["lorem ipsum dolor sit amet"] * 30)
    return "\n\n".join(f"# Heading {i}\n\n{body}" for i in range(num_headings))


class TestChunkProgressStream:
    """Tests for ``chunk_progress`` events emitted by ``index_path_stream``
    during embedding of a single large file. The stream forwards each
    ``on_progress(done, total)`` call from the embedder via a per-file
    ``asyncio.Queue`` — see ``index_path_stream`` for the producer/consumer
    split. These tests pin both the wiring (events flow) and the gate
    (small files stay quiet).
    """

    async def test_emits_chunk_progress_above_threshold(self, components, memory_dir):
        """Big file + low threshold → mid-file ``chunk_progress`` events
        flow with monotonic non-decreasing ``chunks_done`` ending at total.
        """
        (memory_dir / "big.md").write_text(_many_chunk_md(20))
        engine = components.index_engine
        engine._progress_threshold = 1  # always emit for any non-trivial file
        engine._embedder = _FakeProgressEmbedder()

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        chunk_events = [e for e in events if e["type"] == "chunk_progress"]
        assert chunk_events, "expected at least one chunk_progress event for big.md"

        dones = [e["chunks_done"] for e in chunk_events]
        assert dones == sorted(dones), f"chunks_done not monotonic: {dones}"
        total = chunk_events[0]["chunks_total"]
        assert all(e["chunks_total"] == total for e in chunk_events)
        # Final tick must equal total — UI's final-tick render bypass
        # depends on this invariant (otherwise users see "(N-1)/N" right
        # before the file row is replaced).
        assert dones[-1] == total

    async def test_chunk_progress_ordered_before_progress(self, components, memory_dir):
        """Strong invariant: every ``chunk_progress`` event for a file
        must yield BEFORE that file's ``progress`` event. Separated from
        the monotonic test so a future regression in either property is
        immediately attributable.
        """
        (memory_dir / "big.md").write_text(_many_chunk_md(20))
        engine = components.index_engine
        engine._progress_threshold = 1
        engine._embedder = _FakeProgressEmbedder()

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        progress_idx = next(
            i
            for i, e in enumerate(events)
            if e["type"] == "progress" and e["file"].endswith("big.md")
        )
        chunk_indices = [
            i
            for i, e in enumerate(events)
            if e["type"] == "chunk_progress" and e["file"].endswith("big.md")
        ]
        assert chunk_indices, "expected chunk_progress events to assert ordering on"
        assert all(ci < progress_idx for ci in chunk_indices), (
            f"chunk_progress (indices {chunk_indices}) must yield before "
            f"file's progress (index {progress_idx})"
        )

    async def test_no_chunk_progress_below_threshold(self, components, memory_dir):
        """Small file under threshold → no ``chunk_progress`` events emitted.
        Avoids spamming the SSE stream for trivial files.
        """
        (memory_dir / "tiny.md").write_text("# Heading\n\nshort body")
        engine = components.index_engine
        engine._progress_threshold = 100  # well above any realistic chunk count
        engine._embedder = _FakeProgressEmbedder()

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        chunk_events = [e for e in events if e["type"] == "chunk_progress"]
        assert chunk_events == [], (
            f"expected no chunk_progress for small file under threshold, got {chunk_events}"
        )

    async def test_threshold_zero_emits_for_any_file(self, components, memory_dir):
        """``progress_threshold == 0`` is the explicit "always emit" debug
        affordance — useful when validating the SSE plumbing on small
        fixtures or chasing a "I never see chunk_progress" report.
        """
        (memory_dir / "any.md").write_text(_many_chunk_md(8))
        engine = components.index_engine
        engine._progress_threshold = 0
        engine._embedder = _FakeProgressEmbedder()

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        chunk_events = [e for e in events if e["type"] == "chunk_progress"]
        assert chunk_events, "threshold=0 must emit chunk_progress even for small files"

    async def test_chunk_progress_preserves_complete_errors_contract(self, components, memory_dir):
        """Adding ``chunk_progress`` events must not regress the #590
        ``complete.errors`` silent-drop guard. A file that fails embedding
        must still surface its error in ``complete.errors``.
        """

        class _RaisingEmbedder(_FakeProgressEmbedder):
            async def embed_texts(self, texts, *, on_progress=None):
                # Fire one progress event so the chunk path is exercised,
                # then fail — mirrors a partial OpenAI rate-limit failure.
                if on_progress is not None and len(texts) >= 4:
                    on_progress(max(1, len(texts) // 4), len(texts))
                from memtomem.errors import EmbeddingError

                raise EmbeddingError("simulated mid-batch failure")

        (memory_dir / "doomed.md").write_text(_many_chunk_md(20))
        engine = components.index_engine
        engine._progress_threshold = 1
        engine._embedder = _RaisingEmbedder()

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["errors"], (
            "complete.errors must surface the embedding failure even when "
            "chunk_progress events were emitted earlier (#590 regression guard)"
        )
        # ``_index_file`` reports embedding failures as
        # ``"Embedding failed: <exc>"`` — the file path is logged separately
        # via ``logger.error`` (see engine.py near the embedding try/except).
        assert any("Embedding failed" in err for err in complete["errors"])

    async def test_consumer_aclose_cancels_inflight_task(self, components, memory_dir):
        """Generator close (SSE client disconnect) must cancel the in-flight
        ``_index_file`` task so we don't leak embedding work past the SSE
        response lifetime. ``_active_runs`` must return to 0 — same
        invariant as ``test_decrements_on_stream_aclose`` but exercised on
        the new task+queue path.
        """

        class _SlowEmbedder(_FakeProgressEmbedder):
            async def embed_texts(self, texts, *, on_progress=None):
                # Fire one progress event to suspend the generator past
                # the queue.get(), then wait long enough for aclose() to
                # land while the inner task is still parked.
                if on_progress is not None and len(texts) >= 4:
                    on_progress(1, len(texts))
                await asyncio.sleep(60)  # long enough that aclose lands first
                return [[0.0] * self._dim for _ in texts]

        (memory_dir / "slow.md").write_text(_many_chunk_md(20))
        engine = components.index_engine
        engine._progress_threshold = 1
        engine._embedder = _SlowEmbedder()
        assert engine._active_runs == 0

        gen = engine.index_path_stream(memory_dir, recursive=True)
        # Discovery event arrives first now (#743). Consume it and continue —
        # the actual subject of this test is the chunk_progress event the
        # slow embedder parks on.
        first = await gen.__anext__()
        assert first["type"] == "discovery"
        first = await gen.__anext__()
        assert first["type"] == "chunk_progress"
        assert engine._active_runs == 1

        await gen.aclose()
        # ``_active_runs`` must return to 0 even though the inner task
        # was cancelled mid-embedding.
        assert engine._active_runs == 0
        assert engine.is_active is False


class _ShortArrayEmbedder(_FakeProgressEmbedder):
    """Returns one fewer vector than inputs — the exact partial-failure shape
    a flaky HTTP endpoint produces. Bypasses the per-provider count guard so
    it reaches the engine's zip-site defense-in-depth check directly.
    """

    async def embed_texts(self, texts, *, on_progress=None):
        return [[0.0] * self._dim for _ in texts][:-1]


class TestShortEmbeddingArrayGuard:
    """Issue #1563: a short embedding array must abort the file with zero DB
    writes — never silently ``zip``-truncate into BM25-only chunks whose
    content_hash is nonetheless committed, which would classify them
    ``unchanged`` on every later pass and never re-embed them (a permanent,
    silent semantic-search hole).
    """

    async def test_short_array_surfaces_error_and_writes_nothing(self, components, memory_dir):
        notes = memory_dir / "big.md"
        notes.write_text(_many_chunk_md(20))
        engine = components.index_engine
        # Match the DB's configured vector dimension (the live embedder is
        # lazy and reports 0 until loaded) so a healthy pass would upsert
        # cleanly — isolating the short-array failure from any dim skew.
        dim = components.config.embedding.dimension
        engine._embedder = _ShortArrayEmbedder(dim)

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["errors"], "short embedding array must surface an error"
        assert any("Embedding failed" in err for err in complete["errors"])
        assert complete["retryable_errors"] == []
        # The distinguishing pin vs. the bug: the buggy ``zip`` would have
        # committed N-1 chunks here. With the guard, the file stays un-hashed
        # and nothing lands.
        chunks = await components.storage.list_chunks_by_source(notes)
        assert chunks == [], "no chunks may be committed when embedding truncates"

    async def test_reindex_recovers_after_short_array(self, components, memory_dir):
        """The crux of #1563: because the failed pass wrote nothing (and thus
        recorded no content_hash), a later pass with a healthy embedder
        re-embeds the file cleanly instead of skipping it as ``unchanged``.
        """
        notes = memory_dir / "big.md"
        notes.write_text(_many_chunk_md(20))
        engine = components.index_engine
        dim = components.config.embedding.dimension

        engine._embedder = _ShortArrayEmbedder(dim)
        _ = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        assert await components.storage.list_chunks_by_source(notes) == []

        # Healthy embedder on the next trigger — a poisoned content_hash would
        # have made ``compute_diff`` see the file as ``unchanged`` and skip it.
        engine._embedder = _FakeProgressEmbedder(dim)
        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]
        complete = next(e for e in events if e.get("type") == "complete")
        assert complete["indexed_chunks"] >= 1, (
            "file must re-embed cleanly on recovery; a poisoned content_hash "
            "would have skipped it as unchanged (issue #1563)"
        )
        assert await components.storage.list_chunks_by_source(notes), (
            "chunks must land on the recovery pass"
        )


# ===========================================================================
# 1.b _active_runs / is_active counter
# ===========================================================================


class TestActiveRunsCounter:
    """Tests for ``IndexEngine.is_active`` / ``_active_runs``.

    The counter feeds ``GET /api/indexing/active`` so the web UI's header
    indicator (#582 item 4.11) survives page reloads and reaches second
    tabs. It must cover all three public entry points. It stays independent
    of ``_index_lock``: runs also span discovery, gaps between files, and
    lock-wait periods where ``asyncio.Lock.locked()`` would misreport
    (since #1574 item 6 the stream takes the lock per file, but the
    counter contract is unchanged).
    """

    async def test_idle_engine_is_not_active(self, components):
        assert components.index_engine.is_active is False
        assert components.index_engine._active_runs == 0

    async def test_active_during_index_path(self, components, memory_dir):
        """Counter goes 0 → 1 while ``index_path`` is awaiting and back to
        0 after it returns. Use a gate to make the lifecycle deterministic
        without timing assumptions.
        """
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine
        gate = asyncio.Event()
        orig = engine._index_file

        async def blocked(fp, force=False, namespace=None, **_kwargs):
            # ``**_kwargs`` absorbs ``on_chunk_progress`` (added in the
            # per-chunk progress feature) so the patch stays compatible
            # with both stream and non-stream callers.
            await gate.wait()
            return await orig(fp, force, namespace=namespace)

        engine._index_file = blocked  # type: ignore[method-assign]
        try:
            assert engine.is_active is False
            task = asyncio.create_task(engine.index_path(memory_dir))
            # A few yields so the task reaches the lock + the patched
            # ``_index_file`` and parks on ``gate.wait()``.
            for _ in range(3):
                await asyncio.sleep(0)
            assert engine.is_active is True
            gate.set()
            await task
            assert engine.is_active is False
            assert engine._active_runs == 0
        finally:
            engine._index_file = orig  # type: ignore[method-assign]

    async def test_active_during_index_path_stream(self, components, memory_dir):
        """The counter must track stream runs across discovery and the gaps
        between files, where no lock is held — an active-state endpoint
        that read ``_index_lock.locked()`` would flicker off there even
        though the stream now takes the lock per file (#1574 item 6).
        """
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine
        assert engine.is_active is False

        gen = engine.index_path_stream(memory_dir, recursive=True)
        first = await gen.__anext__()
        # ``discovery`` arrives first when the path resolves to a real
        # file or directory (#743); ``progress`` / ``complete`` only when
        # the dir is empty or the path is invalid (legacy paths).
        assert first.get("type") in ("discovery", "progress", "complete")
        assert engine.is_active is True

        async for _ in gen:
            pass
        assert engine.is_active is False
        assert engine._active_runs == 0

    async def test_active_concurrent_runs(self, components, memory_dir):
        """Counter, not boolean — two parallel ``index_path`` calls both
        bump it to 2 even though their per-file work is serialized (since
        #2105 by each file's L2 sidecar, not by a run-wide ``_index_lock``);
        ``_active_runs += 1`` sits outside every lock.
        """
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine
        gate = asyncio.Event()
        orig = engine._index_file

        async def blocked(fp, force=False, namespace=None, **_kwargs):
            await gate.wait()
            return await orig(fp, force, namespace=namespace)

        engine._index_file = blocked  # type: ignore[method-assign]
        try:
            t1 = asyncio.create_task(engine.index_path(memory_dir))
            t2 = asyncio.create_task(engine.index_path(memory_dir))
            for _ in range(5):
                await asyncio.sleep(0)
            assert engine._active_runs == 2
            gate.set()
            await asyncio.gather(t1, t2)
            assert engine._active_runs == 0
            assert engine.is_active is False
        finally:
            engine._index_file = orig  # type: ignore[method-assign]

    async def test_stream_serializes_against_index_path(self, components, memory_dir):
        """The stream's per-file work cannot start while an ``index_path`` run
        is mid-file on the same file (#1574 item 6).

        The exclusion moved in #2105: ``index_path`` no longer holds
        ``_index_lock`` for its run, so what parks the stream here is the
        file's L2 sidecar — specifically ``async_noncreating_file_lock``'s layer-1
        in-process guard on ``.notes.md.lock``, which the bulk run now takes
        per file. The pinned property is unchanged: no two indexers work one
        file at the same time.
        """
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine
        gate = asyncio.Event()
        orig = engine._index_file
        calls = {"n": 0}

        async def first_call_blocked(fp, force=False, namespace=None, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:  # only index_path's call parks, holding the sidecar
                await gate.wait()
            return await orig(fp, force, namespace=namespace)

        engine._index_file = first_call_blocked  # type: ignore[method-assign]
        try:
            locked_run = asyncio.create_task(engine.index_path(memory_dir))
            for _ in range(5):
                await asyncio.sleep(0)
            assert calls["n"] == 1, "index_path must be parked inside its file's work"

            gen = engine.index_path_stream(memory_dir, recursive=True)
            ev = await gen.__anext__()
            assert ev["type"] == "discovery"  # discovery needs no lock
            nxt = asyncio.create_task(gen.__anext__())
            for _ in range(10):
                await asyncio.sleep(0)
            assert not nxt.done(), (
                "stream produced a per-file event while index_path held the file's sidecar"
            )

            gate.set()
            await locked_run
            ev = await nxt
            assert ev["type"] in ("chunk_progress", "progress")
            async for _ in gen:
                pass
        finally:
            engine._index_file = orig  # type: ignore[method-assign]

    async def test_stream_aclose_while_parked_on_index_lock(self, components, memory_dir):
        """Cancelling a stream whose runner is waiting on ``_index_lock``
        must unwind cleanly: counter back to 0 and the lock not leaked
        (#1574 item 6 cancellation contract)."""
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine

        await engine._index_lock.acquire()  # stand in for a concurrent locked run
        try:
            gen = engine.index_path_stream(memory_dir, recursive=True)
            ev = await gen.__anext__()
            assert ev["type"] == "discovery"
            nxt = asyncio.create_task(gen.__anext__())
            for _ in range(5):
                await asyncio.sleep(0)
            assert not nxt.done()

            nxt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await nxt
            assert engine._active_runs == 0
            assert engine.is_active is False
        finally:
            engine._index_lock.release()
        assert not engine._index_lock.locked(), "cancelled stream leaked _index_lock"

    async def test_decrements_on_stream_aclose(self, components, memory_dir):
        """Async-generator path relies on ``GeneratorExit`` triggering the
        ``finally`` block when the consumer aborts mid-stream (the
        realistic SSE-disconnect case). Locks the contract in so a
        future refactor that swaps ``try/finally`` for, say, an
        ``ExitStack`` doesn't silently break cancellation cleanup.
        """
        # Two files so the generator suspends between yields rather
        # than running through to ``complete`` before we can ``aclose``.
        (memory_dir / "a.md").write_text("# A\n\nfirst")
        (memory_dir / "b.md").write_text("# B\n\nsecond")
        engine = components.index_engine
        assert engine.is_active is False

        gen = engine.index_path_stream(memory_dir, recursive=True)
        # Discovery arrives first (#743); skip past it to land on progress
        # so the aclose still tests cancellation between per-file events.
        ev = await gen.__anext__()
        assert ev.get("type") == "discovery"
        ev = await gen.__anext__()
        assert ev.get("type") == "progress"
        assert engine._active_runs == 1

        await gen.aclose()
        assert engine.is_active is False
        assert engine._active_runs == 0

    async def test_decrements_on_exception(self, components, memory_dir):
        """``finally`` must restore the counter when the inner work raises.
        Otherwise a single failing run would stick ``is_active`` on
        ``True`` until process restart.
        """
        notes = memory_dir / "notes.md"
        notes.write_text("# Keep\n\nContent.")
        engine = components.index_engine
        orig = engine._index_file

        async def boom(fp, force=False, namespace=None, **_kwargs):
            raise RuntimeError("simulated failure")

        engine._index_file = boom  # type: ignore[method-assign]
        try:
            with pytest.raises(RuntimeError):
                await engine.index_file(notes)
            assert engine.is_active is False
            assert engine._active_runs == 0
        finally:
            engine._index_file = orig  # type: ignore[method-assign]

    async def test_decrements_on_task_cancellation(self, components, memory_dir):
        """SSE client-disconnect path: when the consumer task is cancelled
        mid-stream, the async generator's ``finally`` must still run so the
        counter returns to 0. ``test_decrements_on_stream_aclose`` covers
        the explicit ``aclose()`` call; this case exercises the path where
        cancellation propagates from outside the generator (the realistic
        Starlette ``StreamingResponse`` shape — #640).
        """
        (memory_dir / "a.md").write_text("# A\n\nfirst")
        (memory_dir / "b.md").write_text("# B\n\nsecond")
        engine = components.index_engine

        async def consume():
            async for _ in engine.index_path_stream(memory_dir, recursive=True):
                # Yield so the cancel can land between yields rather than
                # racing the generator to completion.
                await asyncio.sleep(0)

        task = asyncio.create_task(consume())
        for _ in range(50):
            await asyncio.sleep(0)
            if engine._active_runs == 1:
                break
        assert engine._active_runs == 1, "stream should have entered before cancel"

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        # Cleanup may need the generator's ``finally`` to run on stack
        # unwind; give the loop a few ticks before asserting.
        for _ in range(50):
            if engine._active_runs == 0:
                break
            await asyncio.sleep(0)
        assert engine.is_active is False
        assert engine._active_runs == 0

    async def test_decrements_through_generator_wrapper_on_cancel(self, components, memory_dir):
        """Mirrors the SSE route's ``_generate()`` wrapper shape: an outer
        async generator that wraps ``index_path_stream`` and catches
        ``Exception`` (but not ``BaseException`` / ``CancelledError``).
        Pins that this stacked-generator path is also clean under task
        cancellation — the production code shape behind #640.
        """
        (memory_dir / "a.md").write_text("# A\n\nfirst")
        (memory_dir / "b.md").write_text("# B\n\nsecond")
        engine = components.index_engine

        async def wrapper():
            try:
                async for event in engine.index_path_stream(memory_dir, recursive=True):
                    yield f"data: {event}"
            except Exception:
                yield "data: error"

        async def consume():
            async for _ in wrapper():
                await asyncio.sleep(0)

        task = asyncio.create_task(consume())
        for _ in range(50):
            await asyncio.sleep(0)
            if engine._active_runs == 1:
                break
        assert engine._active_runs == 1, "stream should have entered before cancel"

        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        for _ in range(50):
            if engine._active_runs == 0:
                break
            await asyncio.sleep(0)
        assert engine.is_active is False
        assert engine._active_runs == 0


# ===========================================================================
# 2. _resolve_namespace
# ===========================================================================


class TestResolveNamespace:
    """Tests for IndexEngine._resolve_namespace."""

    async def test_explicit_namespace_wins(self, components, memory_dir):
        """Explicit namespace parameter should override everything."""
        engine = components.index_engine
        fp = memory_dir / "file.md"
        result = engine._resolve_namespace(fp, "my-ns")
        assert result == "my-ns"

    async def test_auto_ns_folder_based(self, components, memory_dir):
        """With auto_ns enabled, derives namespace from parent folder."""
        engine = components.index_engine
        engine._ns_config = NamespaceConfig(enable_auto_ns=True)

        sub = memory_dir / "project-x"
        sub.mkdir()
        fp = sub / "notes.md"
        fp.write_text("# Notes", encoding="utf-8")

        result = engine._resolve_namespace(fp, None)
        assert result == "project-x"

    async def test_auto_ns_skips_memory_root(self, components, memory_dir):
        """Auto-ns should NOT use the memory_dir root itself as namespace."""
        engine = components.index_engine
        engine._ns_config = NamespaceConfig(enable_auto_ns=True)

        fp = memory_dir / "notes.md"
        fp.write_text("# Notes", encoding="utf-8")

        result = engine._resolve_namespace(fp, None)
        # Should fall back to default, not use memory_dir folder name
        assert result is None  # "default" is treated as no namespace

    async def test_no_auto_no_explicit_returns_none(self, components, memory_dir):
        """Without auto_ns and no explicit ns, returns None."""
        engine = components.index_engine
        engine._ns_config = NamespaceConfig(enable_auto_ns=False, default_namespace="default")

        fp = memory_dir / "file.md"
        result = engine._resolve_namespace(fp, None)
        assert result is None

    async def test_custom_default_namespace(self, components, memory_dir):
        """Non-'default' default_namespace should be returned."""
        engine = components.index_engine
        engine._ns_config = NamespaceConfig(enable_auto_ns=False, default_namespace="work")

        fp = memory_dir / "file.md"
        result = engine._resolve_namespace(fp, None)
        assert result == "work"


# ===========================================================================
# 2b. _resolve_namespace with NamespacePolicyRule
# ===========================================================================


#: What both bulk paths report for ``mixed.md`` stored under ``aaa`` and ``bbb``.
_MIXED_FORCE_REFUSAL = (
    "mixed.md: chunks span several namespaces (aaa, bbb) and a forced re-index "
    "would put every current chunk in one namespace, so this file was skipped. "
    "To do that on purpose, run `mm index --force --namespace <name> <file>`, "
    "or `mm index --reassign-namespaces <file>` to use the namespace the "
    "current rules give. With embeddings enabled, a successful run of either "
    "command also re-embeds the file. A forced re-index that keeps the "
    "namespaces apart needs a separate file for each. A plain `mm index <file>` "
    "does not restore missing vectors for chunks it reports as unchanged."
)


def _install_rules(engine, rules, *, enable_auto_ns=False, default_namespace="default"):
    """Swap an engine's namespace config + rebuild its pre-compiled rule specs.

    Mirrors the constructor wiring in IndexEngine.__init__ so tests can exercise
    different rule sets without standing up a fresh component stack.
    """
    from memtomem.indexing.engine import _build_exclude_spec

    engine._ns_config = NamespaceConfig(
        enable_auto_ns=enable_auto_ns,
        default_namespace=default_namespace,
        rules=rules,
    )
    engine._ns_rule_specs = [(_build_exclude_spec([rule.path_glob]), rule) for rule in rules]
    engine._warned_empty_parent_rules = set()


class TestNamespacePolicyRules:
    """Tests for IndexEngine._resolve_namespace with rule-based policy."""

    async def test_no_rules_preserves_existing_behavior(self, components, memory_dir):
        """rules=[] → priority chain behaves exactly like the pre-rules path."""
        engine = components.index_engine
        _install_rules(engine, [])

        fp = memory_dir / "notes.md"
        assert engine._resolve_namespace(fp, None) is None
        assert engine._resolve_namespace(fp, "explicit") == "explicit"

    async def test_rule_match_returns_namespace(self, components, memory_dir):
        """A matching rule returns its namespace."""
        engine = components.index_engine
        rule_glob = f"{memory_dir.as_posix()}/**"
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=rule_glob, namespace="matched")],
        )

        fp = memory_dir / "sub" / "notes.md"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "matched"

    async def test_first_match_wins(self, components, memory_dir):
        """When multiple rules match, the earliest one wins."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="first"),
                NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="second"),
            ],
        )

        fp = memory_dir / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "first"

    async def test_explicit_ns_beats_rules(self, components, memory_dir):
        """Explicit namespace argument takes priority over any rule match."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled"),
            ],
        )

        fp = memory_dir / "notes.md"
        assert engine._resolve_namespace(fp, "explicit") == "explicit"

    async def test_rules_beat_auto_ns(self, components, memory_dir):
        """A rule match wins over enable_auto_ns folder derivation."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled"),
            ],
            enable_auto_ns=True,
        )

        sub = memory_dir / "project-x"
        sub.mkdir()
        fp = sub / "notes.md"
        fp.write_text("# Notes")

        # Without rules this would have returned "project-x" (see
        # TestResolveNamespace.test_auto_ns_folder_based).
        assert engine._resolve_namespace(fp, None) == "ruled"

    async def test_parent_placeholder_substitution(self, components, memory_dir):
        """``{parent}`` expands to the matched file's parent folder name."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="gdrive:{parent}",
                ),
            ],
        )

        sub = memory_dir / "team-alpha"
        sub.mkdir()
        fp = sub / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "gdrive:team-alpha"

    async def test_home_tilde_in_path_glob_expanded(self):
        """Leading ``~/`` in path_glob expands at load time."""
        rule = NamespacePolicyRule(path_glob="~/some/path/**", namespace="home")
        assert not rule.path_glob.startswith("~"), rule.path_glob
        assert rule.path_glob.endswith("/some/path/**")

    async def test_parent_placeholder_empty_parent_falls_through(
        self, components, memory_dir, caplog
    ):
        """When ``{parent}`` expands to an empty string the rule is skipped and
        the next fallback (here: default_namespace) is returned. Also verifies
        the skip is logged once per rule index.
        """
        import logging

        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(path_glob="**", namespace="prefix:{parent}"),
            ],
            default_namespace="fallback",
        )

        # A path whose parent is "/" — parent.name == "" on POSIX.
        fp = Path("/root-level.md")

        with caplog.at_level(logging.WARNING, logger="memtomem.indexing.engine"):
            assert engine._resolve_namespace(fp, None) == "fallback"
            # Second call on the same rule index must not re-log.
            assert engine._resolve_namespace(fp, None) == "fallback"

        skip_warnings = [r for r in caplog.records if "parent name empty" in r.getMessage()]
        assert len(skip_warnings) == 1, [r.getMessage() for r in skip_warnings]

    async def test_case_insensitive_matching(self, components, memory_dir):
        """Glob matching is case-insensitive — same semantics as exclude_patterns."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**/.CLAUDE/**",
                    namespace="claude",
                ),
            ],
        )

        sub = memory_dir / "proj" / ".claude"
        sub.mkdir(parents=True)
        fp = sub / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "claude"

    async def test_literal_namespace_no_placeholder(self, components, memory_dir):
        """A namespace template without ``{parent}`` is returned verbatim."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="literal-label",
                ),
            ],
        )

        fp = memory_dir / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "literal-label"

    def test_unknown_placeholder_rejected_at_load(self):
        """``{unknown}`` in namespace raises a ValidationError at construction."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="foo:{unknown}")
        assert "unknown placeholder" in str(excinfo.value).lower()

    def test_namespace_length_limit_rejected_at_load(self):
        """A namespace over 128 chars raises a ValidationError."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="x" * 129)
        assert "128" in str(excinfo.value)

    # ---- {ancestor:N} placeholder (issue #296) -----------------------------

    async def test_ancestor_placeholder_grandparent(self, components, memory_dir):
        """``{ancestor:1}`` picks the folder above the immediate parent —
        the canonical #296 shape (``.../<project-id>/memory/<file>``)."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="claude:{ancestor:1}",
                ),
            ],
        )

        proj = memory_dir / "FOO" / "memory"
        proj.mkdir(parents=True)
        fp = proj / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "claude:FOO"

    async def test_ancestor_zero_equals_parent(self, components, memory_dir):
        """``{ancestor:0}`` is equivalent to ``{parent}`` — the immediate
        parent folder name. Codified so the two placeholders stay in sync."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="a0:{ancestor:0}",
                ),
            ],
        )

        sub = memory_dir / "team-alpha"
        sub.mkdir()
        fp = sub / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "a0:team-alpha"

    async def test_ancestor_out_of_range_falls_through(self, components, memory_dir, caplog):
        """An out-of-range ``{ancestor:N}`` skips the rule and falls through,
        logging once per rule index (same shape as the empty-parent skip)."""
        import logging

        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="deep:{ancestor:99}",
                ),
            ],
            default_namespace="fallback",
        )

        fp = memory_dir / "notes.md"
        fp.write_text("# Notes")

        with caplog.at_level(logging.WARNING, logger="memtomem.indexing.engine"):
            assert engine._resolve_namespace(fp, None) == "fallback"
            # Second call on the same rule index must not re-log.
            assert engine._resolve_namespace(fp, None) == "fallback"

        skip_warnings = [r for r in caplog.records if "ancestor:99" in r.getMessage()]
        assert len(skip_warnings) == 1, [r.getMessage() for r in skip_warnings]

    async def test_ancestor_combined_with_literal(self, components, memory_dir):
        """Ancestor placeholder composes with literal prefixes/suffixes like
        ``{parent}`` does — template parsing is position-preserving."""
        engine = components.index_engine
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/**",
                    namespace="{ancestor:1}/sub",
                ),
            ],
        )

        proj = memory_dir / "BAR" / "memory"
        proj.mkdir(parents=True)
        fp = proj / "notes.md"
        fp.write_text("# Notes")

        assert engine._resolve_namespace(fp, None) == "BAR/sub"

    def test_ancestor_without_index_rejected_at_load(self):
        """Bare ``{ancestor}`` without an integer spec is a configuration
        error — the caller must say which level."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="bad:{ancestor}")
        assert "requires an integer index" in str(excinfo.value)

    def test_ancestor_non_integer_spec_rejected_at_load(self):
        """``{ancestor:abc}`` is rejected — spec must parse as int."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="bad:{ancestor:abc}")
        assert "non-negative integer" in str(excinfo.value)

    def test_ancestor_negative_index_rejected_at_load(self):
        """Negative indices would wrap into ``parents[-1]`` (filesystem
        root) — reject explicitly instead of silently doing the wrong thing."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="bad:{ancestor:-1}")
        assert "non-negative" in str(excinfo.value)

    def test_parent_with_format_spec_rejected_at_load(self):
        """``{parent:N}`` is ambiguous — force users to switch to the
        ``{ancestor:N}`` spelling rather than silently padding/truncating."""
        with pytest.raises(ValidationError) as excinfo:
            NamespacePolicyRule(path_glob="**", namespace="bad:{parent:1}")
        assert "ancestor" in str(excinfo.value).lower()


# ===========================================================================
# 2c. discover_indexable_files + resolve_namespaces_for (preview-namespace)
# ===========================================================================


class TestPreviewHelpers:
    """Public helpers powering both ``trigger_index`` and the
    ``preview-namespace`` route. The two paths must walk the same file
    set and resolve the same namespaces, otherwise the UI's preview echo
    silently disagrees with the actually-applied result."""

    async def test_discover_indexable_files_handles_single_file(self, components, memory_dir):
        engine = components.index_engine
        fp = memory_dir / "single.md"
        fp.write_text("# Single", encoding="utf-8")

        files = engine.discover_indexable_files(fp)
        assert files == [fp.resolve()]

    @pytest.mark.parametrize("path_scope", ["configured", "explicit"])
    async def test_single_file_preview_skips_an_excluded_file(
        self, components, memory_dir, path_scope
    ):
        """The file branch applies the same exclusion as the directory walk.

        Indexing refuses an excluded file in either scope, so listing it in
        the preview promised a row that never lands (#2483).
        """
        engine = components.index_engine
        engine._config.exclude_patterns = ["**/draft.md"]
        draft = memory_dir / "draft.md"
        draft.write_text("# Draft", encoding="utf-8")
        (memory_dir / "final.md").write_text("# Final", encoding="utf-8")

        walked = engine.discover_indexable_files(memory_dir, path_scope=path_scope)
        assert {f.name for f in walked} == {"final.md"}
        assert engine.discover_indexable_files(draft, path_scope=path_scope) == []

    async def test_excluded_single_file_reports_no_files_on_both_index_paths(
        self, components, memory_dir
    ):
        """``index_path`` and ``index_path_stream`` count what the preview lists."""
        engine = components.index_engine
        engine._config.exclude_patterns = ["**/draft.md"]
        draft = memory_dir / "draft.md"
        draft.write_text("# Draft\n\nBody.\n", encoding="utf-8")

        stats = await engine.index_path(draft)
        events = [ev async for ev in engine.index_path_stream(draft, recursive=False)]
        complete = next(e for e in events if e.get("type") == "complete")

        assert stats.total_files == 0
        assert complete["total_files"] == 0
        assert complete["resolved_namespaces"] == []

    async def test_discover_indexable_files_handles_directory(self, components, memory_dir):
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A", encoding="utf-8")
        (memory_dir / "b.md").write_text("# B", encoding="utf-8")

        files = engine.discover_indexable_files(memory_dir)
        names = {f.name for f in files}
        assert names == {"a.md", "b.md"}

    async def test_discover_indexable_files_outside_memory_dirs(self, components, tmp_path):
        """Out-of-memory_dirs returns empty — same trust gate as
        ``index_path``. The route layer turns this into a 403; the engine
        helper must not leak file enumeration outside the boundary."""
        engine = components.index_engine
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "leak.md").write_text("# Leak", encoding="utf-8")

        assert engine.discover_indexable_files(outside) == []

    async def test_explicit_index_path_outside_memory_dirs(self, components, tmp_path):
        """A caller-selected one-shot path is indexable without registering it."""
        engine = components.index_engine
        outside = tmp_path / "outside-explicit"
        outside.mkdir()
        note = outside / "note.md"
        note.write_text("# Explicit\n\nOne-shot content.\n", encoding="utf-8")

        stats = await engine.index_path(outside, path_scope="explicit")

        assert stats.total_files == 1
        assert stats.indexed_chunks > 0
        assert engine.discover_indexable_files(outside) == []

    async def test_configured_index_path_outside_reports_error(self, components, tmp_path):
        engine = components.index_engine
        outside = tmp_path / "outside-configured"
        outside.mkdir()

        stats = await engine.index_path(outside)

        assert stats.total_files == 0
        assert stats.errors
        assert "outside configured memory directories" in stats.errors[0]

    async def test_explicit_missing_path_reports_error(self, components, tmp_path):
        stats = await components.index_engine.index_path(
            tmp_path / "missing", path_scope="explicit"
        )

        assert stats.total_files == 0
        assert stats.errors
        assert "index path does not exist" in stats.errors[0]

    async def test_resolve_namespaces_for_uniform(self, components, memory_dir):
        """All files under the memory_dir root with default config →
        single ``None`` entry (untagged, ``default_namespace == 'default'``
        carve-out)."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A", encoding="utf-8")
        (memory_dir / "b.md").write_text("# B", encoding="utf-8")

        files = engine.discover_indexable_files(memory_dir)
        assert await engine.resolve_namespaces_for(files) == [None]

    async def test_resolve_namespaces_for_rule_variance(self, components, memory_dir):
        """The motivating case for the list shape: a folder where rules
        split files into two namespaces. A scalar response would silently
        lie about which namespace was applied."""
        engine = components.index_engine
        (memory_dir / "alpha").mkdir()
        (memory_dir / "beta").mkdir()
        (memory_dir / "alpha" / "a.md").write_text("# A", encoding="utf-8")
        (memory_dir / "beta" / "b.md").write_text("# B", encoding="utf-8")
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/alpha/**",
                    namespace="ns-alpha",
                ),
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/beta/**",
                    namespace="ns-beta",
                ),
            ],
        )

        files = engine.discover_indexable_files(memory_dir)
        result = await engine.resolve_namespaces_for(files)
        assert result == ["ns-alpha", "ns-beta"]

    async def test_resolve_namespaces_for_sorts_with_none_last(self, components, memory_dir):
        """``None`` (untagged) sorts after named namespaces — UI renders
        named NSes first, then the untagged sentinel, in stable order."""
        engine = components.index_engine
        (memory_dir / "ruled").mkdir()
        (memory_dir / "ruled" / "r.md").write_text("# R", encoding="utf-8")
        (memory_dir / "untagged.md").write_text("# U", encoding="utf-8")
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/ruled/**",
                    namespace="zeta-ruled",
                ),
            ],
        )

        files = engine.discover_indexable_files(memory_dir)
        # zeta-ruled is alphabetically *after* a hypothetical None — confirm
        # None doesn't naively win the sort.
        result = await engine.resolve_namespaces_for(files)
        assert result == ["zeta-ruled", None]

    async def test_walk_matches_index_walk(self, components, memory_dir):
        """File-set parity contract: ``discover_indexable_files`` returns
        exactly the files ``index_path`` would visit, so the preview
        cannot disagree with the actually-applied namespace set."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A", encoding="utf-8")
        (memory_dir / "sub").mkdir()
        (memory_dir / "sub" / "nested.md").write_text("# Nested", encoding="utf-8")
        # Hidden / excluded files must be filtered out by both paths.
        (memory_dir / ".hidden.md").write_text("# Hidden", encoding="utf-8")

        # Public helper.
        public = set(engine.discover_indexable_files(memory_dir, recursive=True))
        # Internal walker — what ``_index_path_inner`` calls today.
        internal = set(engine._discover_files(memory_dir, recursive=True))
        assert public == internal


# ===========================================================================
# 2c. Bulk namespace prepass + typed retryable per-file failures (issue #2018)
# ===========================================================================


class TestBulkNamespacePrepass:
    """The bulk paths resolve per-file namespaces in a prepass, before any
    write: a store that cannot answer fails the whole run as the typed,
    retryable error instead of a flattened string in ``stats.errors``. The
    per-file write still resolves inside its own critical section — a
    concurrent writer may have moved a file since the prepass — and a
    lookup failure there fails that file closed, with its retryable type
    kept in ``stats.retryable_errors`` (issue #2018). Successful writes then
    replace their positional prepass entry in the namespace echo with the
    authoritative in-lock answer (issue #2019)."""

    async def test_stream_honors_a_namespace_moved_after_the_prepass(self, components, memory_dir):
        """The in-lock resolution stays authoritative: a file whose stored
        namespace changes between the prepass and its turn in the stream is
        stamped with the *current* namespace, not the prepass snapshot —
        stamping the snapshot would silently undo the concurrent write
        (the #2005 failure shape)."""
        engine = components.index_engine
        a = memory_dir / "a.md"
        b = memory_dir / "b.md"
        a.write_text("# A\n\nalpha", encoding="utf-8")
        b.write_text("# B\n\nfirst", encoding="utf-8")

        moved = False
        events = []
        async for ev in engine.index_path_stream(memory_dir, recursive=True):
            events.append(ev)
            # First per-file completion: the prepass has run, ``b.md`` has
            # not been processed yet. Move it — and change it again after
            # the move, so the stream's own pass has an upsert to stamp.
            if not moved and ev.get("type") == "progress":
                b.write_text("# B\n\nfirst\n\nmoved entry", encoding="utf-8")
                await engine.index_file(b, namespace="aaa", ingress_guarded=True)
                b.write_text("# B\n\nfirst\n\nmoved entry\n\nnewer entry", encoding="utf-8")
                moved = True

        assert moved, "the stream yielded no per-file progress event"
        # The namespace alone would also hold if the stream had skipped or
        # failed ``b.md`` — the move above set it. Pin that the stream's own
        # pass wrote the post-move content, and did so without error, so the
        # namespace assertion is about a write the stream actually made.
        complete = next(ev for ev in events if ev["type"] == "complete")
        assert complete["errors"] == []
        assert complete["resolved_namespaces"] == ["aaa", None]
        assert complete["applied_namespaces"] == ["aaa", None]
        chunks = await components.storage.list_chunks_by_source(b)
        assert any("newer entry" in c.content for c in chunks)
        assert await components.storage.namespaces_for_source(b) == ["aaa"]

    async def test_bulk_echo_replaces_a_stale_prepass_namespace(
        self, components, memory_dir, monkeypatch
    ):
        """The gathered path reports the authoritative in-lock answer, not a
        stale prepass value and not the union of both values."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nnew content", encoding="utf-8")

        namespace_lookups = 0

        async def namespace_after_move(_source, **kwargs):
            nonlocal namespace_lookups
            namespace_lookups += 1
            if namespace_lookups == 1:
                return ["old"]
            if namespace_lookups == 2:
                return ["new"]
            raise AssertionError(f"unexpected namespace lookup #{namespace_lookups}")

        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            namespace_after_move,
        )

        stats = await engine.index_path(memory_dir, recursive=True)

        monkeypatch.undo()
        assert stats.resolved_namespaces == ("new",)
        assert stats.applied_namespaces == ("new",)
        assert await components.storage.namespaces_for_source(fp) == ["new"]

    async def test_index_file_result_marks_only_namespace_bearing_upserts(
        self, components, memory_dir
    ):
        """Applied ``None`` is distinguishable from a missing no-write key."""
        engine = components.index_engine
        fp = memory_dir / "untagged.md"
        fp.write_text("# U\n\nplain note", encoding="utf-8")

        first = await engine._index_file(fp, force=False)
        second = await engine._index_file(fp, force=False)

        assert first["indexed"] > 0
        assert "resolved_namespace" in first
        assert first["resolved_namespace"] is None
        assert second["indexed"] == 0
        assert "resolved_namespace" not in second

    async def test_public_index_file_echoes_only_namespace_bearing_upserts(
        self, components, memory_dir
    ):
        """The single-file wrapper forwards applied ``None`` by key presence,
        while an unchanged second pass has no applied namespace to echo."""
        engine = components.index_engine
        fp = memory_dir / "untagged-public.md"
        fp.write_text("# U\n\nplain note", encoding="utf-8")

        first = await engine.index_file(fp)
        second = await engine.index_file(fp)

        assert first.indexed_chunks > 0
        assert first.resolved_namespaces == (None,)
        assert first.applied_namespaces == (None,)
        assert second.indexed_chunks == 0
        assert second.resolved_namespaces == ()
        assert second.applied_namespaces == ()

    async def test_bulk_unchanged_and_delete_only_namespaces_are_preview_only(
        self, components, memory_dir
    ):
        """Bulk keeps the historical namespace echo for no-write outcomes,
        but neither an unchanged pass nor a delete-only pass is authoritative."""
        engine = components.index_engine
        fp = memory_dir / "no-write.md"
        fp.write_text("# N\n\ncontent", encoding="utf-8")

        first = await engine.index_path(memory_dir, recursive=True)
        unchanged = await engine.index_path(memory_dir, recursive=True)
        fp.write_text("", encoding="utf-8")
        delete_only = await engine.index_path(memory_dir, recursive=True)

        assert first.applied_namespaces == (None,)
        assert unchanged.indexed_chunks == 0
        assert unchanged.resolved_namespaces == (None,)
        assert unchanged.applied_namespaces == ()
        assert delete_only.indexed_chunks == 0
        assert delete_only.deleted_chunks > 0
        assert delete_only.resolved_namespaces == (None,)
        assert delete_only.applied_namespaces == ()

    async def test_bulk_echo_keeps_positional_fallbacks_around_exceptions(
        self, components, memory_dir, monkeypatch
    ):
        """Exceptions must not compact results and shift later namespaces."""
        engine = components.index_engine
        for name in ("a.md", "b.md", "c.md"):
            (memory_dir / name).write_text(f"# {name}\n\ncontent", encoding="utf-8")

        monkeypatch.setattr(
            engine,
            "_resolve_namespaces_per_file",
            AsyncMock(return_value=["fallback-a", "fallback-b", "fallback-c"]),
        )

        async def fake_index_file(fp, *_args, **_kwargs):
            if fp.name == "a.md":
                raise RuntimeError("raised failure")
            if fp.name == "b.md":
                return {
                    "total": 0,
                    "indexed": 0,
                    "skipped": 0,
                    "deleted": 0,
                    "errors": ["returned failure"],
                }
            return {
                "total": 1,
                "indexed": 1,
                "skipped": 0,
                "deleted": 0,
                "errors": [],
                "resolved_namespace": "actual-c",
            }

        monkeypatch.setattr(engine, "_index_file", fake_index_file)

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.resolved_namespaces == ("actual-c", "fallback-a", "fallback-b")
        assert stats.applied_namespaces == ("actual-c",)
        assert set(stats.applied_namespaces) <= set(stats.resolved_namespaces)

    async def test_bulk_applied_subset_collapses_same_namespace_overlap(
        self, components, memory_dir, monkeypatch
    ):
        """A namespace applied by one file is not preview-only merely because
        another failed file contributed the same preview value."""
        engine = components.index_engine
        for name in ("a.md", "b.md"):
            (memory_dir / name).write_text(f"# {name}\n\ncontent", encoding="utf-8")

        monkeypatch.setattr(
            engine,
            "_resolve_namespaces_per_file",
            AsyncMock(return_value=["shared", "shared"]),
        )

        async def fake_index_file(fp, *_args, **_kwargs):
            if fp.name == "a.md":
                raise RuntimeError("raised failure")
            return {
                "total": 1,
                "indexed": 1,
                "skipped": 0,
                "deleted": 0,
                "errors": [],
                "resolved_namespace": "shared",
            }

        monkeypatch.setattr(engine, "_index_file", fake_index_file)

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.resolved_namespaces == ("shared",)
        assert stats.applied_namespaces == ("shared",)
        assert set(stats.applied_namespaces) <= set(stats.resolved_namespaces)

    async def test_a_mid_run_lookup_failure_writes_nothing_for_that_file(
        self, components, memory_dir, monkeypatch
    ):
        """Fail-closed: when the authoritative in-lock lookup fails, the file
        is skipped — writing any guessed namespace (prepass snapshot or rule
        fallback) would be the silent move #2005 exists to prevent."""
        engine = components.index_engine
        fp = memory_dir / "kept.md"
        fp.write_text("# K\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        fp.write_text("# K\n\nfirst entry\n\nsecond entry", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            AsyncMock(side_effect=[["personal"], RuntimeError("store down")]),
        )

        await engine.index_path(memory_dir, recursive=True)

        monkeypatch.undo()
        chunks = await components.storage.list_chunks_by_source(fp)
        assert not any("second entry" in c.content for c in chunks)
        assert await components.storage.namespaces_for_source(fp) == ["personal"]

    async def test_stream_stamps_each_files_own_namespace(self, components, memory_dir):
        """The per-file values are positionally mapped — with rules splitting
        the walk into two namespaces, each file's chunks carry its own, not
        its neighbour's."""
        engine = components.index_engine
        (memory_dir / "alpha").mkdir()
        (memory_dir / "beta").mkdir()
        a = memory_dir / "alpha" / "a.md"
        b = memory_dir / "beta" / "b.md"
        a.write_text("# A\n\nalpha", encoding="utf-8")
        b.write_text("# B\n\nbeta", encoding="utf-8")
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/alpha/**", namespace="ns-alpha"
                ),
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/beta/**", namespace="ns-beta"
                ),
            ],
        )

        async for _ in engine.index_path_stream(memory_dir, recursive=True):
            pass

        assert await components.storage.namespaces_for_source(a) == ["ns-alpha"]
        assert await components.storage.namespaces_for_source(b) == ["ns-beta"]

    async def test_stream_complete_event_echoes_the_applied_namespaces(
        self, components, memory_dir
    ):
        """The ``complete`` event's ``resolved_namespaces`` reports the same
        distinct-sorted set the write actually applied."""
        engine = components.index_engine
        (memory_dir / "alpha").mkdir()
        (memory_dir / "alpha" / "a.md").write_text("# A\n\nalpha", encoding="utf-8")
        (memory_dir / "untagged.md").write_text("# U\n\nplain", encoding="utf-8")
        _install_rules(
            engine,
            [
                NamespacePolicyRule(
                    path_glob=f"{memory_dir.as_posix()}/alpha/**", namespace="ns-alpha"
                ),
            ],
        )

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]

        complete = next(ev for ev in events if ev["type"] == "complete")
        assert complete["resolved_namespaces"] == ["ns-alpha", None]
        assert complete["applied_namespaces"] == ["ns-alpha", None]

    async def test_a_mid_run_lookup_failure_is_flagged_retryable(
        self, components, memory_dir, monkeypatch
    ):
        """The direct regression pin for the flattening bug: a store that
        answers the prepass and then dies mid-run still fails that file, but
        the failure keeps its retryable type in ``stats.retryable_errors`` —
        the old shape type-erased it into an ordinary error string."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A\n\nalpha", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            AsyncMock(side_effect=[[], RuntimeError("store down")]),
        )

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.retryable_errors != ()
        assert stats.retryable_errors == stats.errors
        assert stats.resolved_namespaces == (None,)
        assert stats.applied_namespaces == ()

    async def test_stream_complete_event_flags_mid_run_lookup_failures_retryable(
        self, components, memory_dir, monkeypatch
    ):
        """Same marker on the stream variant's ``complete`` event — SSE has
        no other channel for the type."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A\n\nalpha", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            AsyncMock(side_effect=[[], RuntimeError("store down")]),
        )

        events = [ev async for ev in engine.index_path_stream(memory_dir, recursive=True)]

        complete = next(ev for ev in events if ev["type"] == "complete")
        assert complete["retryable_errors"] != []
        assert complete["retryable_errors"] == complete["errors"]
        assert complete["resolved_namespaces"] == [None]
        assert complete["applied_namespaces"] == []

    async def test_a_permanent_per_file_failure_is_not_flagged_retryable(
        self, components, memory_dir, monkeypatch
    ):
        """The marker is a subset, not an alias, of ``errors``: an ordinary
        per-file failure stays out of ``retryable_errors``, or the field
        would tell callers to retry broken files."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A\n\nalpha", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "upsert_chunks",
            AsyncMock(side_effect=RuntimeError("disk full")),
        )

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.errors != ()
        assert stats.retryable_errors == ()

    async def test_a_prepass_failure_stops_the_run_before_any_write(
        self, components, memory_dir, monkeypatch
    ):
        """A store that answers once and then stops fails the run *before*
        any write, as the typed retryable error — not as a flattened string
        inside a successful-looking stats object."""
        from memtomem.errors import NamespaceResolutionError, RetryableError

        engine = components.index_engine
        a = memory_dir / "a.md"
        b = memory_dir / "b.md"
        a.write_text("# A\n\nalpha", encoding="utf-8")
        b.write_text("# B\n\nbeta", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            AsyncMock(side_effect=[[], RuntimeError("store down")]),
        )

        with pytest.raises(NamespaceResolutionError) as excinfo:
            await engine.index_path(memory_dir, recursive=True)

        assert isinstance(excinfo.value, RetryableError)
        assert await components.storage.list_chunks_by_source(a) == []
        assert await components.storage.list_chunks_by_source(b) == []

    async def test_bulk_stamps_default_for_the_untagged_carveout(self, components, memory_dir):
        """The untagged carve-out resolves to ``None`` in the write path,
        which skips the stamp — the stored spelling is the chunk model's
        own default."""
        engine = components.index_engine
        fp = memory_dir / "untagged.md"
        fp.write_text("# U\n\nplain note", encoding="utf-8")

        await engine.index_path(memory_dir, recursive=True)

        assert await components.storage.namespaces_for_source(fp) == ["default"]

    async def test_bulk_echo_still_reports_the_untagged_carveout_as_none(
        self, components, memory_dir
    ):
        """The ``resolved_namespaces`` echo keeps ``None`` for untagged —
        the carve-out sentinel, distinct from the stored spelling."""
        engine = components.index_engine
        (memory_dir / "untagged.md").write_text("# U\n\nplain note", encoding="utf-8")

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.resolved_namespaces == (None,)

    async def test_bulk_preservation_still_wins_without_force(self, components, memory_dir):
        """A bulk re-index carrying no caller intent must not move a file
        out of its stored namespace, even when the rules now say otherwise —
        the in-lock resolution preserves the stored value."""
        engine = components.index_engine
        fp = memory_dir / "kept.md"
        fp.write_text("# K\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        # Content change so the re-index actually re-upserts the chunks —
        # an unchanged file skips the UPSERT and would pass vacuously.
        fp.write_text("# K\n\nfirst entry\n\nsecond entry", encoding="utf-8")

        stats = await engine.index_path(memory_dir, recursive=True)

        assert await components.storage.namespaces_for_source(fp) == ["personal"]
        assert stats.resolved_namespaces == ("personal",)

    async def test_bulk_force_preserves_stored_namespace(self, components, memory_dir):
        """``force=True`` means re-embed, never re-namespace (#2061).

        It used to skip preservation so it could double as "apply changed
        rules", which silently collapsed agent-scoped chunks whenever the
        documented embedding-reset recovery was run. Rule application is now
        ``reassign_namespaces``; force keeps the stored namespace and reports
        that the rules disagree."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert await components.storage.namespaces_for_source(fp) == ["personal"]
        assert stats.resolved_namespaces == ("personal",)
        assert stats.namespaces_preserved_against_rules == 1
        assert stats.namespaces_reassigned == 0

    async def test_bulk_force_preserves_agent_runtime_namespace(self, components, memory_dir):
        """#2061 as reported: the documented recovery step
        (``mm embedding-reset`` then ``mm index --force``) must not move an
        agent session's chunks into a namespace a default search reads."""
        engine = components.index_engine
        fp = memory_dir / "2026-08-19--agent-runtime-planner-abcdef0123456789.md"
        fp.write_text("# D\n\ndecision: use Envoy instead of Kong", encoding="utf-8")
        await engine.index_file(fp, namespace="agent-runtime:planner", ingress_guarded=True)

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert await components.storage.namespaces_for_source(fp) == ["agent-runtime:planner"]
        assert stats.applied_namespaces == ("agent-runtime:planner",)

    async def test_bulk_reassign_applies_rules(self, components, memory_dir):
        """``reassign_namespaces=True`` is the opt-in that *does* re-resolve,
        and it reports every move it made."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        stats = await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

        assert await components.storage.namespaces_for_source(fp) == ["ruled"]
        assert stats.resolved_namespaces == ("ruled",)
        assert stats.namespaces_reassigned == 1
        assert stats.namespace_moves == ({"from": "personal", "to": "ruled", "files": 1},)
        assert stats.namespaces_preserved_against_rules == 0

    async def test_reassign_implies_force_so_unchanged_files_move(self, components, memory_dir):
        """An unchanged file skips the upsert, so rule application without
        force would migrate only the files that happened to change."""
        engine = components.index_engine
        fp = memory_dir / "untouched.md"
        fp.write_text("# U\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        stats = await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

        assert await components.storage.namespaces_for_source(fp) == ["ruled"]
        assert stats.indexed_chunks >= 1
        assert stats.namespaces_reassigned == 1

    async def test_reassign_rejects_an_explicit_namespace(self, components, memory_dir):
        """The two ask for different targets; the engine refuses rather than
        letting the explicit namespace silently win."""
        engine = components.index_engine
        (memory_dir / "n.md").write_text("# N\n\nentry", encoding="utf-8")

        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.index_path(
                memory_dir, recursive=True, namespace="pinned", reassign_namespaces=True
            )
        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.index_file(
                memory_dir / "n.md", namespace="pinned", reassign_namespaces=True
            )

    async def test_no_advisory_when_rules_agree_with_the_stored_namespace(
        self, components, memory_dir
    ):
        """A file the rules would assign exactly where it already sits has
        not been "preserved against" anything — no advisory."""
        engine = components.index_engine
        fp = memory_dir / "agrees.md"
        fp.write_text("# A\n\nentry", encoding="utf-8")
        await engine.index_file(fp, namespace="ruled", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert stats.namespaces_preserved_against_rules == 0

    async def test_force_refuses_a_mixed_namespace_file_and_keeps_going(
        self, components, memory_dir, monkeypatch
    ):
        """Force rewrites *every* row, so a file whose chunks span namespaces
        would collapse into one — refuse that file, permanently, and index
        the rest of the tree anyway."""
        engine = components.index_engine
        mixed = memory_dir / "mixed.md"
        mixed.write_text("# M\n\nfirst entry", encoding="utf-8")
        clean = memory_dir / "clean.md"
        clean.write_text("# C\n\nclean entry", encoding="utf-8")

        async def _stored(path, **kwargs):
            return ["aaa", "bbb"] if Path(path).name == "mixed.md" else []

        monkeypatch.setattr(components.storage, "namespaces_for_source", _stored)

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        # Named exactly once: the exception carries no filename because the
        # bulk wrapper prefixes the basename when it flattens per-file errors.
        (refusal,) = [err for err in stats.errors if err.count("mixed.md") == 1]
        # The whole text, so that dropping any sentence fails here (#4442).
        # The old first remedy, a re-run without --force, restores no vectors
        # after an embedding reset; TestMixedNamespaceRefusalRemedies checks
        # what each sentence claims.
        assert refusal == _MIXED_FORCE_REFUSAL
        assert "without --force" not in refusal
        # Permanent: re-running changes nothing, so it must not be queued for
        # retry alongside genuine store outages.
        assert stats.retryable_errors == ()
        # The absolute path stays in the log: the web complete event forwards
        # bulk error strings verbatim.
        assert not any(str(memory_dir) in err for err in stats.errors)
        # The clean file in the same run was still indexed.
        assert stats.indexed_chunks >= 1

    async def test_stream_force_refuses_a_mixed_namespace_file_and_keeps_going(
        self, components, memory_dir, monkeypatch
    ):
        """Stream parity: the refusal is a per-file error there too, not an
        aborted run."""
        engine = components.index_engine
        (memory_dir / "mixed.md").write_text("# M\n\nfirst entry", encoding="utf-8")
        (memory_dir / "clean.md").write_text("# C\n\nclean entry", encoding="utf-8")

        async def _stored(path, **kwargs):
            return ["aaa", "bbb"] if Path(path).name == "mixed.md" else []

        monkeypatch.setattr(components.storage, "namespaces_for_source", _stored)

        events = [
            ev async for ev in engine.index_path_stream(memory_dir, recursive=True, force=True)
        ]

        complete = next(ev for ev in events if ev["type"] == "complete")
        assert [err for err in complete["errors"] if "mixed.md" in err] == [_MIXED_FORCE_REFUSAL]
        assert complete["retryable_errors"] == []
        assert complete["indexed_chunks"] >= 1

    async def test_force_still_cleans_up_an_emptied_mixed_file(
        self, components, memory_dir, monkeypatch
    ):
        """An emptied source writes no namespace, so there is nothing to
        collapse — the stale-row cleanup must run ahead of the refusal rather
        than leaving a deleted file's chunks searchable forever."""
        engine = components.index_engine
        fp = memory_dir / "emptied.md"
        fp.write_text("# E\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="aaa", ingress_guarded=True)
        fp.write_text("", encoding="utf-8")

        async def _stored(path, **kwargs):
            return ["aaa", "bbb"]

        monkeypatch.setattr(components.storage, "namespaces_for_source", _stored)

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert stats.errors == ()
        assert stats.deleted_chunks >= 1

    async def test_reassign_fails_closed_when_the_stored_lookup_fails(
        self, components, memory_dir, monkeypatch
    ):
        """Reassignment reads the stored namespace to report the move it is
        about to make; a store that cannot answer must stop the run, not
        reassign blind."""
        engine = components.index_engine
        (memory_dir / "a.md").write_text("# A\n\nalpha", encoding="utf-8")
        monkeypatch.setattr(
            components.storage,
            "namespaces_for_source",
            AsyncMock(side_effect=RuntimeError("store down")),
        )

        from memtomem.errors import NamespaceResolutionError

        with pytest.raises(NamespaceResolutionError):
            await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

    async def test_a_committed_move_survives_a_failing_summary_hook(
        self, components, memory_dir, monkeypatch
    ):
        """The summary refresh runs after the chunk transaction commits, so a
        failure there must not erase a move that already happened."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        monkeypatch.setattr(
            "memtomem.indexing.summarizer.maybe_update_ai_summary",
            AsyncMock(side_effect=RuntimeError("summary boom")),
        )

        stats = await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

        assert stats.namespaces_reassigned == 1
        assert await components.storage.namespaces_for_source(fp) == ["ruled"]
        assert any("summary" in err for err in stats.errors)

    async def test_stream_reports_the_same_namespace_counters(self, components, memory_dir):
        """Stream and non-stream must not disagree about what a run did to
        namespaces — the CLI reads the stream, the API reads the stats."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        events = [
            ev async for ev in engine.index_path_stream(memory_dir, recursive=True, force=True)
        ]
        complete = next(ev for ev in events if ev["type"] == "complete")

        assert complete["namespaces_preserved_against_rules"] == 1
        assert complete["namespaces_reassigned"] == 0
        assert complete["namespace_moves"] == []

    async def test_stream_reports_reassignment_moves(self, components, memory_dir):
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )

        events = [
            ev
            async for ev in engine.index_path_stream(
                memory_dir, recursive=True, reassign_namespaces=True
            )
        ]
        complete = next(ev for ev in events if ev["type"] == "complete")

        assert complete["namespaces_reassigned"] == 1
        assert complete["namespace_moves"] == [{"from": "personal", "to": "ruled", "files": 1}]

    async def test_a_failed_upsert_is_not_counted_as_a_move(
        self, components, memory_dir, monkeypatch
    ):
        """A move is only real once its write commits."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        monkeypatch.setattr(
            components.storage,
            "upsert_chunks",
            AsyncMock(side_effect=RuntimeError("disk full")),
        )

        stats = await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

        assert stats.errors != ()
        assert stats.namespaces_reassigned == 0
        assert stats.namespace_moves == ()

    async def test_no_advisory_when_no_rule_covers_the_file(self, components, memory_dir):
        """Under a stock config — no rules, no auto_ns — nothing has chosen a
        namespace for an agent-scoped file, so preservation has not overruled
        anything. Reporting one here would hand the user a command that
        performs exactly the #2061 damage."""
        engine = components.index_engine
        fp = memory_dir / "2026-08-19--agent-runtime-planner-abcdef0123456789.md"
        fp.write_text("# D\n\ndecision: use Envoy", encoding="utf-8")
        await engine.index_file(fp, namespace="agent-runtime:planner", ingress_guarded=True)

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert await components.storage.namespaces_for_source(fp) == ["agent-runtime:planner"]
        assert stats.namespaces_preserved_against_rules == 0

    async def test_the_dimension_gate_also_keeps_the_decision(
        self, components, memory_dir, monkeypatch
    ):
        """The other post-resolution no-write return. Parameterising by hand
        rather than by fixture: the two branches fail for different reasons
        and a shared assertion would hide which one regressed."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        # dimension 0 with a real model name is the "embedder failed to
        # initialise" refusal, not the BM25-only opt-in.
        monkeypatch.setattr(type(components.embedder), "dimension", property(lambda _self: 0))
        monkeypatch.setattr(
            type(components.embedder), "model_name", property(lambda _self: "bge-m3")
        )

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        assert any("dimension=0" in err for err in stats.errors), stats.errors
        assert stats.namespaces_preserved_against_rules == 1
        assert stats.namespaces_reassigned == 0

    async def test_preview_helpers_refuse_the_same_flag_pair_as_the_write(
        self, components, memory_dir
    ):
        """A preview that answered for reassign+explicit would describe an
        operation ``index_path`` rejects."""
        engine = components.index_engine
        fp = memory_dir / "n.md"
        fp.write_text("# N\n\nentry", encoding="utf-8")

        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.effective_namespace_for(fp, "pinned", reassign=True)
        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.namespace_decision_for(fp, "pinned", reassign=True)
        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.resolve_namespaces_for([fp], "pinned", reassign=True)

    async def test_namespace_decision_for_exposes_the_refusal_to_pinning_callers(
        self, components, memory_dir, monkeypatch
    ):
        """A caller that pins the namespace bypasses the refusal, so it needs
        to see the reason, not just the value. This is what the web
        chunk-delete path reads before it pins (#2061)."""
        engine = components.index_engine
        fp = memory_dir / "mixed.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")

        async def _stored(path, **kwargs):
            return ["aaa", "agent-runtime:planner"]

        monkeypatch.setattr(components.storage, "namespaces_for_source", _stored)

        decision = await engine.namespace_decision_for(fp, force=True)

        assert decision.reason == "mixed_force_refused"
        assert decision.stored == ("aaa", "agent-runtime:planner")
        # The value on its own looks like an ordinary answer — which is
        # precisely why pinning it silently collapses the file.
        assert await engine.effective_namespace_for(fp, force=True) == decision.target

    async def test_a_post_resolution_failure_still_reports_the_advisory(
        self, components, memory_dir, monkeypatch
    ):
        """Resolution ran, so "this file kept a namespace the rules disagree
        with" is true even though the embed failed and nothing was written.
        Dropping the decision here would under-report a partial run."""
        engine = components.index_engine
        fp = memory_dir / "moved.md"
        fp.write_text("# M\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        monkeypatch.setattr(
            components.embedder,
            "embed_texts",
            AsyncMock(side_effect=RuntimeError("embedder down")),
        )
        monkeypatch.setattr(type(components.embedder), "dimension", property(lambda _self: 8))

        stats = await engine.index_path(memory_dir, recursive=True, force=True)

        # Pin the branch, not just "something failed": a different early
        # return (dimension gate, chunker) would satisfy a bare error check
        # while never reaching the resolution this test is about.
        assert any("Embedding failed" in err for err in stats.errors), stats.errors
        assert stats.namespaces_preserved_against_rules == 1
        # No write happened, so nothing counts as moved.
        assert stats.namespaces_reassigned == 0

    async def test_untagged_default_is_not_reported_as_a_move(self, components, memory_dir):
        """``None`` and ``"default"`` are the same state by two names, so a
        file that never moved must not be counted as one."""
        engine = components.index_engine
        fp = memory_dir / "untagged.md"
        fp.write_text("# U\n\nplain note", encoding="utf-8")
        await engine.index_path(memory_dir, recursive=True)

        stats = await engine.index_path(memory_dir, recursive=True, reassign_namespaces=True)

        assert stats.namespaces_preserved_against_rules == 0
        assert stats.namespaces_reassigned == 0
        assert stats.namespace_moves == ()


class TestMixedNamespaceRefusalRemedies:
    """#4442: what the mixed-namespace refusal says about each way out.

    The state is the one the refusal meets after
    ``mm embedding-reset --mode apply-current``: a file whose two chunks sit in
    two namespaces, a rule that names a third, and no vectors.
    """

    _BODY_ONE = "first section sentence here. " * 40
    _BODY_TWO = "second section sentence here. " * 40

    @classmethod
    def _text(cls, tag: str) -> str:
        return f"# t\n\n## one\n\n> tags: [{tag}]\n\n{cls._BODY_ONE}\n\n## two\n\n{cls._BODY_TWO}\n"

    @staticmethod
    async def _rows(components, fp) -> dict[str, str]:
        chunks = await components.storage.list_chunks_by_source(fp)
        return {str(c.id): c.metadata.namespace for c in chunks}

    async def _seed(self, components, memory_dir):
        engine = components.index_engine
        embedder = AsyncMock()
        embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        embedder.dimension = 1024
        embedder.model_name = "stub"
        engine._embedder = embedder
        fp = memory_dir / "mixed.md"
        fp.write_text(self._text("alpha"), encoding="utf-8")
        await engine.index_file(fp, namespace="first", ingress_guarded=True)
        chunks = await components.storage.list_chunks_by_source(fp)
        assert len(chunks) == 2
        moved = str(chunks[1].id)
        db = components.storage._get_db()
        db.execute("UPDATE chunks SET namespace = ? WHERE id = ?", ("second", moved))
        db.commit()
        rows = await self._rows(components, fp)
        assert sorted(rows.values()) == ["first", "second"]
        assert len(await components.storage.get_embeddings_for_chunks(list(rows))) == 2
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="ruled")],
        )
        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )
        assert await components.storage.get_embeddings_for_chunks(list(rows)) == {}
        embedder.embed_texts.reset_mock()
        return fp, rows, embedder

    async def test_force_skips_the_file_and_embeds_nothing(self, components, memory_dir):
        fp, rows, embedder = await self._seed(components, memory_dir)

        stats = await components.index_engine.index_path(memory_dir, force=True)

        assert [err for err in stats.errors if "so this file was skipped" in err]
        assert await self._rows(components, fp) == rows
        assert await components.storage.get_embeddings_for_chunks(list(rows)) == {}
        embedder.embed_texts.assert_not_awaited()

    async def test_a_plain_run_leaves_unchanged_chunks_without_vectors(
        self, components, memory_dir
    ):
        fp, rows, _ = await self._seed(components, memory_dir)

        stats = await components.index_engine.index_path(memory_dir)

        assert not stats.errors
        assert (stats.indexed_chunks, stats.skipped_chunks) == (0, 2)
        assert stats.chunks_missing_vectors == 2
        assert await self._rows(components, fp) == rows
        assert await components.storage.get_embeddings_for_chunks(list(rows)) == {}

    async def test_a_plain_run_after_a_tag_edit_restores_no_vector_either(
        self, components, memory_dir
    ):
        """A tag edit is written without embedding, so that chunk is still
        one the run reports as unchanged."""
        fp, rows, embedder = await self._seed(components, memory_dir)
        fp.write_text(self._text("beta"), encoding="utf-8")

        stats = await components.index_engine.index_path(memory_dir)

        assert not stats.errors
        chunks = await components.storage.list_chunks_by_source(fp)
        assert {str(c.id) for c in chunks} == set(rows)
        assert any("beta" in c.metadata.tags for c in chunks)
        assert (stats.indexed_chunks, stats.skipped_chunks) == (0, 2)
        assert stats.chunks_missing_vectors == 2
        assert await components.storage.get_embeddings_for_chunks(list(rows)) == {}
        embedder.embed_texts.assert_not_awaited()

    async def test_force_with_a_namespace_moves_and_embeds_every_chunk(
        self, components, memory_dir
    ):
        fp, rows, _ = await self._seed(components, memory_dir)

        stats = await components.index_engine.index_path(memory_dir, force=True, namespace="chosen")

        assert not stats.errors
        after = await self._rows(components, fp)
        assert set(after) == set(rows)
        assert sorted(after.values()) == ["chosen", "chosen"]
        assert set(await components.storage.get_embeddings_for_chunks(list(after))) == set(after)

    async def test_reassign_moves_to_the_ruled_namespace_and_embeds_every_chunk(
        self, components, memory_dir
    ):
        fp, rows, _ = await self._seed(components, memory_dir)

        stats = await components.index_engine.index_path(memory_dir, reassign_namespaces=True)

        assert not stats.errors
        after = await self._rows(components, fp)
        assert set(after) == set(rows)
        assert sorted(after.values()) == ["ruled", "ruled"]
        assert set(await components.storage.get_embeddings_for_chunks(list(after))) == set(after)


class TestBoundNewSourceNamespace:
    """``new_source_namespace`` — the session-inheritance slot (#2104).

    A caller whose writes are bound to a context namespace (an MCP agent
    session, a ``mem_ns_set`` current namespace) passes it here instead of as
    an explicit namespace, so it binds only sources the store has never seen.
    Before the split, ``mem_index`` passed it explicitly and a forced
    re-index restamped every file it touched.
    """

    async def test_binds_only_the_source_with_no_stored_rows(self, components, memory_dir):
        """The headline: a forced re-index under a session leaves the files
        it did not write where they are, and claims the one it did."""
        engine = components.index_engine
        kept = memory_dir / "kept.md"
        kept.write_text("# K\n\npersonal note", encoding="utf-8")
        await engine.index_file(kept, namespace="personal", ingress_guarded=True)
        other_agent = memory_dir / "other.md"
        other_agent.write_text("# O\n\nanother agent's note", encoding="utf-8")
        await engine.index_file(
            other_agent, namespace="agent-runtime:builder", ingress_guarded=True
        )
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# F\n\nwritten during this session", encoding="utf-8")

        stats = await engine.index_path(
            memory_dir,
            recursive=True,
            force=True,
            new_source_namespace="agent-runtime:planner",
        )

        assert await components.storage.namespaces_for_source(kept) == ["personal"]
        assert await components.storage.namespaces_for_source(other_agent) == [
            "agent-runtime:builder"
        ]
        assert await components.storage.namespaces_for_source(fresh) == ["agent-runtime:planner"]
        assert set(stats.applied_namespaces) == {
            "personal",
            "agent-runtime:builder",
            "agent-runtime:planner",
        }
        # Nothing was preserved *against* a rule: the stock config has none.
        assert stats.namespaces_preserved_against_rules == 0
        assert stats.namespaces_reassigned == 0

    async def test_a_stored_file_is_preserved_without_force_too(self, components, memory_dir):
        """The binding is scoped by stored rows, not by ``force`` — an edited
        file keeps its namespace on an ordinary re-index as well."""
        engine = components.index_engine
        fp = memory_dir / "edited.md"
        fp.write_text("# E\n\nfirst entry", encoding="utf-8")
        await engine.index_file(fp, namespace="personal", ingress_guarded=True)
        fp.write_text("# E\n\nfirst entry\n\nsecond entry", encoding="utf-8")

        await engine.index_path(
            memory_dir, recursive=True, new_source_namespace="agent-runtime:planner"
        )

        assert await components.storage.namespaces_for_source(fp) == ["personal"]

    async def test_an_explicit_namespace_still_wins(self, components, memory_dir):
        """Caller intent outranks ambient context, for stored and row-less
        files alike."""
        engine = components.index_engine
        stored = memory_dir / "stored.md"
        stored.write_text("# S\n\nentry", encoding="utf-8")
        await engine.index_file(stored, namespace="personal", ingress_guarded=True)
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# F\n\nentry", encoding="utf-8")

        await engine.index_path(
            memory_dir,
            recursive=True,
            force=True,
            namespace="pinned",
            new_source_namespace="agent-runtime:planner",
        )

        assert await components.storage.namespaces_for_source(stored) == ["pinned"]
        assert await components.storage.namespaces_for_source(fresh) == ["pinned"]

    async def test_a_mixed_file_is_still_refused_under_force(
        self, components, memory_dir, monkeypatch
    ):
        """The binding must not slip past the refusal an explicit namespace
        is allowed to bypass — that bypass is exactly what #2104 was."""
        engine = components.index_engine
        mixed = memory_dir / "mixed.md"
        mixed.write_text("# M\n\nfirst entry", encoding="utf-8")
        clean = memory_dir / "clean.md"
        clean.write_text("# C\n\nclean entry", encoding="utf-8")

        async def _stored(path, **kwargs):
            return ["aaa", "bbb"] if Path(path).name == "mixed.md" else []

        monkeypatch.setattr(components.storage, "namespaces_for_source", _stored)

        stats = await engine.index_path(
            memory_dir,
            recursive=True,
            force=True,
            new_source_namespace="agent-runtime:planner",
        )

        assert [err for err in stats.errors if err.count("mixed.md") == 1]
        assert stats.retryable_errors == ()
        # The clean file in the same run was still indexed, and bound: the
        # stored lookup stays monkeypatched here, so read the run's own
        # authoritative echo rather than the store.
        assert stats.applied_namespaces == ("agent-runtime:planner",)
        assert stats.total_files == 2

    async def test_reassign_rejects_a_bound_namespace(self, components, memory_dir):
        """Both claim the row-less files; the engine refuses rather than
        letting one silently win."""
        engine = components.index_engine
        fp = memory_dir / "n.md"
        fp.write_text("# N\n\nentry", encoding="utf-8")

        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.index_path(
                memory_dir,
                recursive=True,
                reassign_namespaces=True,
                new_source_namespace="agent-runtime:planner",
            )
        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.index_file(
                fp, reassign_namespaces=True, new_source_namespace="agent-runtime:planner"
            )
        with pytest.raises(ValueError, match="cannot be combined"):
            await engine.resolve_namespaces_for(
                [fp], reassign=True, new_source_namespace="agent-runtime:planner"
            )

    async def test_the_preview_answers_for_the_same_operation(self, components, memory_dir):
        """A preview that ignored the binding would promise the rules'
        namespace for a file the write is about to bind (#2005 parity)."""
        engine = components.index_engine
        stored = memory_dir / "stored.md"
        stored.write_text("# S\n\nentry", encoding="utf-8")
        await engine.index_file(stored, namespace="personal", ingress_guarded=True)
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# F\n\nentry", encoding="utf-8")

        assert (
            await engine.effective_namespace_for(
                stored, force=True, new_source_namespace="agent-runtime:planner"
            )
            == "personal"
        )
        assert (
            await engine.effective_namespace_for(
                fresh, force=True, new_source_namespace="agent-runtime:planner"
            )
            == "agent-runtime:planner"
        )
        decision = await engine.namespace_decision_for(
            fresh, force=True, new_source_namespace="agent-runtime:planner"
        )
        assert decision.reason == "bound_new_source"
        assert decision.stored == ()

    async def test_the_stream_path_binds_the_same_way(self, components, memory_dir):
        """The stream run has its own prepass and locked-write hops, so it
        can drift from the non-stream path unless both are pinned."""
        engine = components.index_engine
        stored = memory_dir / "stored.md"
        stored.write_text("# S\n\nentry", encoding="utf-8")
        await engine.index_file(stored, namespace="personal", ingress_guarded=True)
        fresh = memory_dir / "fresh.md"
        fresh.write_text("# F\n\nentry", encoding="utf-8")

        events = [
            ev
            async for ev in engine.index_path_stream(
                memory_dir,
                recursive=True,
                force=True,
                new_source_namespace="agent-runtime:planner",
            )
        ]

        complete = [ev for ev in events if ev["type"] == "complete"]
        assert len(complete) == 1
        assert set(complete[0]["applied_namespaces"]) == {"personal", "agent-runtime:planner"}
        assert await components.storage.namespaces_for_source(stored) == ["personal"]
        assert await components.storage.namespaces_for_source(fresh) == ["agent-runtime:planner"]


# ===========================================================================
# 3. _apply_namespace
# ===========================================================================


class TestApplyNamespace:
    """Tests for IndexEngine._apply_namespace."""

    def test_applies_namespace_to_all_chunks(self):
        """All chunks should get the specified namespace."""
        chunks = [
            _make_chunk_with("content A", namespace="old"),
            _make_chunk_with("content B", namespace="old"),
        ]
        result = IndexEngine._apply_namespace(chunks, "new-ns")
        assert all(c.metadata.namespace == "new-ns" for c in result)

    def test_preserves_other_metadata(self):
        """Other metadata fields should be preserved."""
        chunk = _make_chunk_with(
            "content",
            source="src.md",
            heading=("H1", "H2"),
        )
        chunk_list = [chunk]
        result = IndexEngine._apply_namespace(chunk_list, "project")

        r = result[0]
        assert r.metadata.source_file == Path("src.md")
        assert r.metadata.heading_hierarchy == ("H1", "H2")
        assert r.content == "content"
        assert r.metadata.namespace == "project"

    def test_empty_list(self):
        """Empty chunk list should return empty."""
        assert IndexEngine._apply_namespace([], "ns") == []


# ===========================================================================
# 4. _merge_short_chunks
# ===========================================================================


class TestMergeShortChunks:
    """Tests for the _merge_short_chunks post-processing function."""

    def test_merge_two_short_same_heading(self):
        """Two short chunks from the same file+heading should merge."""
        c1 = _make_chunk_with("short", heading=("H1",))
        c2 = _make_chunk_with("also short", heading=("H1",))

        # min_tokens high enough to trigger merge
        result = _merge_short_chunks([c1, c2], min_tokens=50, max_tokens=2000)
        assert len(result) == 1
        assert "short" in result[0].content
        assert "also short" in result[0].content

    def test_distinct_root_short_chunks_stay_separate(self):
        """Short chunks under distinct top-level roots (e.g. mem_add entries
        ``## Cache Decision`` vs ``## Database Decision``) must not merge,
        even when both are below min_tokens.
        """
        c1 = _make_chunk_with("section one", heading=("H1",))
        c2 = _make_chunk_with("section two", heading=("H2",))

        result = _merge_short_chunks([c1, c2], min_tokens=50, max_tokens=2000)
        assert len(result) == 2

    def test_short_cross_subsection_same_root_merges(self):
        """Short orphan in a subsection merges with the next subsection
        when both share the same top-level root (rescues audit-doc-style
        cross-``##`` micro-chunks).
        """
        summary = _make_chunk_with("short summary", heading=("# Root", "## Summary"))
        first = _make_chunk_with(
            "section body " * 40,
            heading=("# Root", "## 1. Findings", "### Critical Files"),
        )

        result = _merge_short_chunks([summary, first], min_tokens=128, max_tokens=2000)
        assert len(result) == 1

    def test_no_merge_different_sources(self):
        """Chunks from different source files should NOT merge."""
        c1 = _make_chunk_with("file A", source="a.md", heading=("H1",))
        c2 = _make_chunk_with("file B", source="b.md", heading=("H1",))

        result = _merge_short_chunks([c1, c2], min_tokens=50, max_tokens=2000)
        assert len(result) == 2

    def test_already_long_enough(self):
        """Chunks already above min_tokens should not be merged."""
        long_content = "word " * 200  # ~200 tokens
        c1 = _make_chunk_with(long_content, heading=("H1",))
        c2 = _make_chunk_with(long_content, heading=("H1",))

        result = _merge_short_chunks([c1, c2], min_tokens=10, max_tokens=2000)
        assert len(result) == 2

    def test_max_tokens_prevents_overmerge(self):
        """Merging should stop when max_tokens would be exceeded."""
        # Each chunk is ~50 tokens (150 chars / 3)
        content = "x" * 150
        c1 = _make_chunk_with(content, heading=("H1",))
        c2 = _make_chunk_with(content, heading=("H1",))
        c3 = _make_chunk_with(content, heading=("H1",))

        # min_tokens=60 forces merge, max_tokens=110 caps at 2 chunks merged
        result = _merge_short_chunks([c1, c2, c3], min_tokens=60, max_tokens=110)
        assert len(result) >= 2  # should NOT merge all three

    def test_min_tokens_zero_noop(self):
        """min_tokens=0 should skip merging entirely."""
        c1 = _make_chunk_with("a")
        c2 = _make_chunk_with("b")
        result = _merge_short_chunks([c1, c2], min_tokens=0)
        assert len(result) == 2

    def test_single_chunk_noop(self):
        """Single chunk list should be returned as-is."""
        c1 = _make_chunk_with("only one")
        result = _merge_short_chunks([c1], min_tokens=100)
        assert len(result) == 1

    def test_merged_preserves_start_end_lines(self):
        """Merged chunk should span from first start_line to last end_line."""
        c1 = Chunk(
            content="first",
            metadata=ChunkMetadata(
                source_file=Path("t.md"),
                heading_hierarchy=("H1",),
                start_line=1,
                end_line=5,
            ),
        )
        c2 = Chunk(
            content="second",
            metadata=ChunkMetadata(
                source_file=Path("t.md"),
                heading_hierarchy=("H1",),
                start_line=6,
                end_line=10,
            ),
        )
        result = _merge_short_chunks([c1, c2], min_tokens=100, max_tokens=2000)
        assert len(result) == 1
        assert result[0].metadata.start_line == 1
        assert result[0].metadata.end_line == 10

    def test_headingless_chunk_merges_into_next_section(self):
        """Headingless chunk (e.g. frontmatter) should merge into the next heading section."""
        frontmatter = _make_chunk_with("---\ntags: [redis]\n---", heading=())
        section = _make_chunk_with("Redis LRU eviction policy", heading=("## Cache",))

        result = _merge_short_chunks([frontmatter, section], min_tokens=50, max_tokens=2000)
        assert len(result) == 1
        assert "tags:" in result[0].content
        assert "Redis LRU" in result[0].content
        # Adopts the heading hierarchy of the section
        assert result[0].metadata.heading_hierarchy == ("## Cache",)

    def test_headingless_chunk_alone_stays(self):
        """Headingless chunk with no following section stays as-is (already >= min_tokens)."""
        big = _make_chunk_with("x" * 600, heading=())  # ~200 tokens
        result = _merge_short_chunks([big], min_tokens=50, max_tokens=2000)
        assert len(result) == 1

    def test_long_different_headings_stay_separate(self):
        """Long chunks (above min) with different headings stay separate.

        Pass 2 greedy packing respects the hierarchy gate — cross-heading
        merges are only allowed while a chunk is below min_tokens.
        """
        c1 = _make_chunk_with("x" * 600, heading=("## A",))  # ~200 tokens
        c2 = _make_chunk_with("y" * 600, heading=("## B",))  # ~200 tokens
        result = _merge_short_chunks([c1, c2], min_tokens=128, max_tokens=512, target_tokens=384)
        assert len(result) == 2

    def test_headingless_respects_max_tokens(self):
        """Headingless merge should still respect max_tokens."""
        frontmatter = _make_chunk_with("x" * 300, heading=())  # ~100 tokens
        section = _make_chunk_with("y" * 300, heading=("## Big",))  # ~100 tokens

        result = _merge_short_chunks([frontmatter, section], min_tokens=50, max_tokens=110)
        assert len(result) == 2  # would exceed max_tokens

    def test_headingless_chain_merges(self):
        """Multiple headingless chunks before a heading all merge into it."""
        c1 = _make_chunk_with("meta1", heading=())
        c2 = _make_chunk_with("meta2", heading=())
        c3 = _make_chunk_with("actual content", heading=("## Section",))

        result = _merge_short_chunks([c1, c2, c3], min_tokens=50, max_tokens=2000)
        assert len(result) == 1
        assert "meta1" in result[0].content
        assert "meta2" in result[0].content
        assert "actual content" in result[0].content
        assert result[0].metadata.heading_hierarchy == ("## Section",)


# ===========================================================================
# 5. _add_overlap
# ===========================================================================


class TestAddOverlap:
    """Tests for the _add_overlap post-processing function."""

    def test_overlap_between_adjacent_same_source(self):
        """Adjacent chunks from the same file should get overlap content."""
        c1 = _make_chunk_with("First chunk content here")
        c2 = _make_chunk_with("Second chunk content here")

        result = _add_overlap([c1, c2], overlap_tokens=5)

        # c1 should have overlap_after > 0
        assert result[0].metadata.overlap_after > 0
        assert result[0].metadata.overlap_before == 0

        # c2 should have overlap_before > 0
        assert result[1].metadata.overlap_before > 0
        assert result[1].metadata.overlap_after == 0

    def test_single_chunk_no_overlap(self):
        """Single chunk should have no overlap."""
        c = _make_chunk_with("Only chunk")
        result = _add_overlap([c], overlap_tokens=10)
        assert len(result) == 1
        assert result[0].metadata.overlap_before == 0
        assert result[0].metadata.overlap_after == 0

    def test_different_sources_no_overlap(self):
        """Chunks from different files should NOT get overlap."""
        c1 = _make_chunk_with("File A", source="a.md")
        c2 = _make_chunk_with("File B", source="b.md")

        result = _add_overlap([c1, c2], overlap_tokens=10)
        assert result[0].metadata.overlap_after == 0
        assert result[1].metadata.overlap_before == 0

    def test_zero_overlap_noop(self):
        """overlap_tokens=0 should not change chunks."""
        c1 = _make_chunk_with("chunk 1")
        c2 = _make_chunk_with("chunk 2")
        result = _add_overlap([c1, c2], overlap_tokens=0)
        assert result[0].content == "chunk 1"
        assert result[1].content == "chunk 2"

    def test_overlap_content_is_borrowed(self):
        """Overlapped chunk content should contain text from neighbor."""
        c1 = _make_chunk_with("ALPHA content here")
        c2 = _make_chunk_with("BETA content here")

        # overlap_chars = overlap_tokens * 3; use 10 so chars=30 > len of each content
        result = _add_overlap([c1, c2], overlap_tokens=10)

        # c1's content should contain borrowed text from c2
        assert "BETA" in result[0].content
        # c2's content should contain borrowed text from c1
        assert "ALPHA" in result[1].content


# ===========================================================================
# 6. _estimate_tokens
# ===========================================================================


class TestEstimateTokens:
    """Tests for the rough token estimator."""

    def test_empty_string(self):
        assert _estimate_tokens("") == 1  # max(1, 0)

    def test_short_string(self):
        assert _estimate_tokens("hello") >= 1

    def test_longer_string_english(self):
        # 300 ASCII chars -> 300//4 = 75 tokens (English ratio)
        text = "a" * 300
        assert _estimate_tokens(text) == 75

    def test_korean_text(self):
        # Korean text uses ratio=2 when > 30% Korean chars
        text = "안녕하세요 " * 30  # ~180 chars, mostly Korean
        result = _estimate_tokens(text)
        assert result == len(text) // 2


# ===========================================================================
# 7. index_file — full flow with mocked embedder
# ===========================================================================


class TestIndexFile:
    """Integration tests for index_file with mocked embedder."""

    async def test_parent_created_while_waiting_for_index_lock(
        self, bm25_only_components, monkeypatch
    ):
        """An adjacent-only writer must get the first index of its new file (#3345)."""
        components, root = bm25_only_components
        engine = components.index_engine
        path = root / "new" / "note.md"
        queued = asyncio.Event()
        acquire = engine._index_lock.acquire

        async def signal_wait():
            queued.set()
            return await acquire()

        attempted = asyncio.Event()
        sidecar = atomic_mod.async_file_lock
        engine_acquire = atomic_mod.async_noncreating_file_lock

        @contextlib.asynccontextmanager
        async def observe_sidecar(key, *, timeout):
            # The engine's first adjacent acquire comes after the observed L3
            # wait: the fast path took L3 because the directory was missing.
            attempted.set()
            async with engine_acquire(key, timeout=timeout) as held:
                yield held

        monkeypatch.setattr(atomic_mod, "async_noncreating_file_lock", observe_sidecar)
        async with contextlib.AsyncExitStack() as writer:
            async with engine._index_lock:
                monkeypatch.setattr(engine._index_lock, "acquire", signal_wait)
                other = asyncio.create_task(engine.index_file(path))
                await asyncio.wait_for(queued.wait(), 5)
                path.parent.mkdir()
                await writer.enter_async_context(
                    sidecar(atomic_mod.memory_lock_path(path), timeout=5)
                )
                path.write_text("# New note\n\nFirst write.\n", encoding="utf-8")

            # Wait for contention or a premature index, without a scheduling sleep.
            other.add_done_callback(lambda _: attempted.set())
            await asyncio.wait_for(attempted.wait(), 5)
            assert not engine._index_lock.locked()
            first = await engine.index_file(path, namespace="writer", lock_held=True)

        second = await asyncio.wait_for(other, 5)
        assert first.new_chunk_ids
        assert not second.errors and second.indexed_chunks == 0
        chunks = await components.storage.list_chunks_by_source(path)
        assert {chunk.metadata.namespace for chunk in chunks} == {"writer"}

    async def test_missing_parent_pass_refuses_file_recreated_during_hold_snapshot(
        self, bm25_only_components, monkeypatch
    ):
        """A pass entered without L2 because the parent was gone refuses a file
        recreated while awaiting ``source_hold_snapshot`` instead of indexing
        without the file's flock (#4296)."""
        components, root = bm25_only_components
        engine = components.index_engine
        path = root / "recreated" / "note.md"

        entered_snapshot = asyncio.Event()
        release_snapshot = asyncio.Event()
        real_snapshot = components.storage.source_hold_snapshot
        gated = True

        async def blocking_snapshot(source_file, *, as_stored=False):
            nonlocal gated
            if gated:
                gated = False
                entered_snapshot.set()
                await asyncio.wait_for(release_snapshot.wait(), 5)
            return await real_snapshot(source_file, as_stored=as_stored)

        monkeypatch.setattr(components.storage, "source_hold_snapshot", blocking_snapshot)

        reads: list[Path] = []
        real_read = engine_mod._read_source_bytes

        def counting_read(source, *args, **kwargs):
            reads.append(Path(source))
            return real_read(source, *args, **kwargs)

        monkeypatch.setattr(engine_mod, "_read_source_bytes", counting_read)

        task = asyncio.create_task(engine.index_file(path))
        await asyncio.wait_for(entered_snapshot.wait(), 5)

        # While the unlocked pass is suspended before stat, an adjacent-only writer
        # recreates the directory, takes the sidecar flock, and writes the file.
        async with contextlib.AsyncExitStack() as writer:
            path.parent.mkdir()
            await writer.enter_async_context(
                atomic_mod.async_file_lock(atomic_mod.memory_lock_path(path), timeout=5)
            )
            path.write_text(
                "# Recreated\n\nWritten while writer holds sidecar.\n", encoding="utf-8"
            )
            release_snapshot.set()
            # The match tells the engine's refusal from ``wait_for``'s own timeout.
            with pytest.raises(TimeoutError, match="became present while indexing without"):
                await asyncio.wait_for(task, 5)
            assert reads == []
            assert await components.storage.list_chunks_by_source(path) == []

        # Retrying once the writer releases the sidecar indexes the file under L2.
        stats = await engine.index_file(path)
        assert stats.indexed_chunks > 0
        chunks = await components.storage.list_chunks_by_source(path)
        assert len(chunks) == stats.indexed_chunks

    async def test_missing_parent_pass_handles_source_that_remains_absent(
        self, bm25_only_components, monkeypatch
    ):
        """When a file stays missing while ``source_hold_snapshot`` awaits, the
        missing-only pass still holds the vanished source (#4296)."""
        import shutil

        components, root = bm25_only_components
        engine = components.index_engine
        path = root / "vanished" / "note.md"
        path.parent.mkdir()
        path.write_text("# Vanished\n\nTo be removed.\n", encoding="utf-8")
        initial = await engine.index_file(path)
        assert initial.indexed_chunks > 0

        shutil.rmtree(path.parent)

        entered_snapshot = asyncio.Event()
        release_snapshot = asyncio.Event()
        real_snapshot = components.storage.source_hold_snapshot

        async def blocking_snapshot(source_file, *, as_stored=False):
            entered_snapshot.set()
            await asyncio.wait_for(release_snapshot.wait(), 5)
            return await real_snapshot(source_file, as_stored=as_stored)

        monkeypatch.setattr(components.storage, "source_hold_snapshot", blocking_snapshot)

        task = asyncio.create_task(engine.index_file(path))
        await asyncio.wait_for(entered_snapshot.wait(), 5)
        release_snapshot.set()

        stats = await asyncio.wait_for(task, 5)
        assert stats.mutated is True
        assert stats.indexed_chunks == 0
        assert await real_snapshot(path) is not None
        assert len(await components.storage.list_chunks_by_source(path)) == initial.indexed_chunks

    async def test_missing_parent_pass_refuses_unverifiable_stat_without_hold(
        self, bm25_only_components, monkeypatch
    ):
        """A missing-only pass whose ``stat`` fails other than "missing" cannot
        tell that the source is absent, so it raises for a retry under L2 rather
        than writing a ``stat_error`` hold without the file's flock (#4296).

        The source is indexed first: for a chunkless source the hold call only
        clears visibility, so a hold written before the raise would go unseen."""
        import errno
        import shutil

        components, root = bm25_only_components
        engine = components.index_engine
        path = root / "unreadable" / "note.md"
        path.parent.mkdir()
        path.write_text("# Unreadable\n\nIndexed before the parent goes.\n", encoding="utf-8")
        initial = await engine.index_file(path)
        assert initial.indexed_chunks > 0
        shutil.rmtree(path.parent)

        real_snapshot = components.storage.source_hold_snapshot
        real_stat = Path.stat
        failing = False

        async def arming_snapshot(source_file, *, as_stored=False):
            nonlocal failing
            failing = True
            return await real_snapshot(source_file, as_stored=as_stored)

        def stat(self, *args, **kwargs):
            if failing and self == path:
                raise PermissionError(errno.EACCES, "denied", str(self))
            return real_stat(self, *args, **kwargs)

        monkeypatch.setattr(components.storage, "source_hold_snapshot", arming_snapshot)
        monkeypatch.setattr(Path, "stat", stat)

        with pytest.raises(TimeoutError, match="could not be verified missing") as caught:
            await asyncio.wait_for(engine.index_file(path), 5)
        assert isinstance(caught.value.__cause__, PermissionError)
        assert await real_snapshot(path) is None
        assert len(await components.storage.list_chunks_by_source(path)) == initial.indexed_chunks

    async def test_index_markdown_file(self, components, memory_dir):
        """Index a markdown file with two headings; verify chunks stored."""
        md_content = (
            "# Section A\n\nContent for section A.\n\n# Section B\n\nContent for section B.\n"
        )
        md_path = memory_dir / "test_doc.md"
        md_path.write_text(md_content, encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_file(md_path)

        assert stats.total_files == 1
        assert stats.total_chunks > 0
        assert stats.indexed_chunks > 0
        assert mock_embedder.embed_texts.called

    async def test_retryable_embedding_failure_reaches_single_file_stats(
        self, components, memory_dir
    ):
        """A provider outage folded into the per-file result must keep its
        typed retry marker when ``index_file`` constructs ``IndexingStats``."""
        from memtomem.errors import RetryableEmbeddingError

        md_path = memory_dir / "flaky.md"
        md_path.write_text("# Flaky\n\nRetry this content.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=RetryableEmbeddingError("provider unavailable")
        )
        mock_embedder.dimension = components.config.embedding.dimension
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_file(md_path)

        assert stats.errors != ()
        assert stats.retryable_errors == stats.errors

    async def test_unchanged_file_skips_reembedding(self, components, memory_dir):
        """Re-indexing an unchanged file should skip embedding."""
        md_path = memory_dir / "stable.md"
        md_path.write_text("# Title\n\nStable content here.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        # First indexing
        stats1 = await components.index_engine.index_file(md_path)
        assert stats1.indexed_chunks > 0

        call_count_after_first = mock_embedder.embed_texts.call_count

        # Second indexing — no changes
        stats2 = await components.index_engine.index_file(md_path)
        assert stats2.skipped_chunks > 0
        assert stats2.indexed_chunks == 0
        # embed_texts should NOT be called again
        assert mock_embedder.embed_texts.call_count == call_count_after_first

    async def test_force_reindex_reembeds(self, components, memory_dir):
        """force=True should re-embed even unchanged content."""
        md_path = memory_dir / "forced.md"
        md_path.write_text("# Force\n\nForce reindex content.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        call_count_first = mock_embedder.embed_texts.call_count

        stats2 = await components.index_engine.index_file(md_path, force=True)
        assert stats2.indexed_chunks > 0
        assert mock_embedder.embed_texts.call_count > call_count_first

    async def test_unsupported_extension_ignored(self, components, memory_dir):
        """Files with unsupported extensions should return zero chunks."""
        txt_path = memory_dir / "readme.txt"
        txt_path.write_text("Plain text content", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_file(txt_path)
        assert stats.total_chunks == 0
        assert stats.indexed_chunks == 0

    async def test_nonexistent_file(self, components, memory_dir):
        """Non-existent file should return zero counts, not raise."""
        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        fake_path = memory_dir / "does_not_exist.md"
        stats = await components.index_engine.index_file(fake_path)
        assert stats.total_chunks == 0
        assert stats.indexed_chunks == 0

    async def test_namespace_applied_to_indexed_chunks(self, components, memory_dir):
        """Explicit namespace should be applied to stored chunks."""
        md_path = memory_dir / "ns_test.md"
        md_path.write_text("# NS Test\n\nNamespaced content.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path, namespace="project-alpha")

        # Verify through storage that chunks have the namespace
        hashes = await components.storage.get_chunk_hashes(md_path)
        assert len(hashes) > 0  # chunks were stored

    async def test_force_reindex_preserves_chunk_id_for_unchanged(self, components, memory_dir):
        """force=True must keep the same UUID for chunks whose content_hash is unchanged.

        Regression guard for ADR-0005: pre-fix the force path called
        ``delete_by_source`` + fresh ``upsert_chunks``, which generated new
        UUIDs for chunks the caller had no intent to modify.
        """
        md_path = memory_dir / "two_chunks.md"
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 12) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 12) + "\n",
            encoding="utf-8",
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        # Bind id to content so an ID swap (assigning A's id to B and vice
        # versa) fails the test even though the set of ids would still match.
        binding_before = {
            c.content: str(c.id) for c in await components.storage.list_chunks_by_source(md_path)
        }
        assert len(binding_before) >= 2

        await components.index_engine.index_file(md_path, force=True)
        binding_after = {
            c.content: str(c.id) for c in await components.storage.list_chunks_by_source(md_path)
        }

        assert binding_after == binding_before

    async def test_force_reindex_preserves_access_count(self, components, memory_dir):
        """force=True must keep ``access_count`` for chunks whose content is unchanged.

        Regression guard for ADR-0005: pre-fix the force path reset access
        stats to schema defaults because ``delete_by_source`` removed the
        row before fresh insertion.
        """
        md_path = memory_dir / "two_chunks_access.md"
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 12) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 12) + "\n",
            encoding="utf-8",
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        chunks_before = await components.storage.list_chunks_by_source(md_path)
        assert len(chunks_before) >= 2
        # Bump access_count on the second chunk only
        target_id = chunks_before[1].id
        await components.storage.increment_access([target_id])

        ac_before = (await components.storage.get_access_counts([target_id]))[str(target_id)]
        assert ac_before == 1

        await components.index_engine.index_file(md_path, force=True)

        ac_after = (await components.storage.get_access_counts([target_id]))[str(target_id)]
        assert ac_after == 1, (
            f"force-reindex should preserve access_count for unchanged chunks, "
            f"got {ac_after} (pre-fix would be 0)"
        )

    async def test_incremental_reindex_refreshes_line_ranges_without_reembedding_sibling(
        self, components, memory_dir
    ):
        """When a sibling chunk's body shifts line numbers, the unchanged chunk's
        line columns catch up without routing that sibling through embedding.
        """
        md_path = memory_dir / "shift.md"
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 5) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 5) + "\n",
            encoding="utf-8",
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        chunks_before = sorted(
            await components.storage.list_chunks_by_source(md_path),
            key=lambda c: c.metadata.start_line,
        )
        assert len(chunks_before) >= 2
        b_chunk_before = chunks_before[1]
        b_id = b_chunk_before.id
        b_start_before = b_chunk_before.metadata.start_line
        b_content = b_chunk_before.content
        mock_embedder.embed_texts.reset_mock()

        # Insert extra lines in section A so B's start_line shifts.
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 15) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 5) + "\n",
            encoding="utf-8",
        )
        stats = await components.index_engine.index_file(md_path)

        b_chunk_after = await components.storage.get_chunk(b_id)
        assert b_chunk_after is not None, "B chunk lost identity across incremental re-index"
        assert b_chunk_after.metadata.start_line > b_start_before, (
            f"B.start_line should reflect the upward shift; "
            f"before={b_start_before}, after={b_chunk_after.metadata.start_line}"
        )
        assert stats.indexed_chunks == 1
        assert stats.skipped_chunks >= 1
        mock_embedder.embed_texts.assert_awaited_once()
        embedded_texts = mock_embedder.embed_texts.await_args.args[0]
        assert len(embedded_texts) == 1
        assert b_content not in embedded_texts

    async def test_mem_edit_preserves_sibling_chunk_metadata(self, components, memory_dir):
        """End-to-end regression: mem_edit on chunk A leaves chunk B's
        ``access_count`` and ``id`` intact (the spike scenario from ADR-0005).

        Uses the same call pattern as ``server.tools.memory_crud.mem_edit``:
        mutate the source file, then incremental ``index_file``.
        """
        md_path = memory_dir / "edit_pair.md"
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 8) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 8) + "\n",
            encoding="utf-8",
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        chunks = sorted(
            await components.storage.list_chunks_by_source(md_path),
            key=lambda c: c.metadata.start_line,
        )
        assert len(chunks) >= 2
        b_id = chunks[1].id
        await components.storage.increment_access([b_id])

        # Simulate mem_edit's body-only edit on chunk A: rewrite section A,
        # leave section B byte-identical, then incrementally re-index.
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A. EDITED.\n" * 8) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 8) + "\n",
            encoding="utf-8",
        )
        mock_embedder.embed_texts.reset_mock()
        await components.index_engine.index_file(md_path)

        b_after = await components.storage.get_chunk(b_id)
        assert b_after is not None, "Sibling B should keep its UUID across mem_edit"
        ac = (await components.storage.get_access_counts([b_id]))[str(b_id)]
        assert ac == 1, f"Sibling B.access_count should be preserved; got {ac}"
        mock_embedder.embed_texts.assert_awaited_once()
        assert len(mock_embedder.embed_texts.await_args.args[0]) == 1

    async def test_force_reindex_deletes_vanished_chunks(self, components, memory_dir):
        """force=True must drop rows whose hash no longer appears in the file.

        Pre-fix this was guaranteed by ``delete_by_source`` (blanket DELETE);
        post-fix the same end state must hold via ``compute_diff``'s
        ``to_delete`` set + ``delete_chunks``.
        """
        md_path = memory_dir / "vanish.md"
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 8) + "\n"
            "# Section B\n\n" + ("Body for section B.\n" * 8) + "\n",
            encoding="utf-8",
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        chunks_before = await components.storage.list_chunks_by_source(md_path)
        assert len(chunks_before) >= 2

        # Remove Section B from the file entirely.
        md_path.write_text(
            "# Section A\n\n" + ("Body for section A.\n" * 8) + "\n",
            encoding="utf-8",
        )
        stats = await components.index_engine.index_file(md_path, force=True)

        chunks_after = await components.storage.list_chunks_by_source(md_path)
        assert len(chunks_after) == 1, (
            f"force-reindex should drop vanished chunks; "
            f"got {len(chunks_after)} rows after section B was removed"
        )
        assert stats.deleted_chunks >= 1, (
            f"IndexingStats.deleted_chunks should report removals under force; "
            f"got {stats.deleted_chunks}"
        )

    @staticmethod
    def _collapse_sources() -> tuple[str, str]:
        """Two byte-identical sections, then the same file with one of them.

        The body is long enough that each section chunks on its own, so the
        two chunks share a content_hash and differ only by heading.
        """
        body = "identical body sentence here. " * 100 + "\n"
        both = f"# t\n\n## one\n\n{body}\n## two\n\n{body}"
        one = f"# t\n\n## one\n\n{body}"
        return both, one

    async def _assert_collapse_leaves_no_orphans(self, components, memory_dir, *, force):
        """A file collapsing byte-identical chunks must drop the surplus rows.

        Pre-fix the differ keyed deletion on whether the *hash* still appeared
        anywhere, so the ``## two`` rows survived a plain re-index and
        ``--force`` alike, staying searchable under a heading the file no
        longer had (#2123).
        """
        both, one = self._collapse_sources()
        md_path = memory_dir / f"collapse_{'force' if force else 'plain'}.md"
        md_path.write_text(both, encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        before = await components.storage.list_chunks_by_source(md_path)
        assert len(before) >= 2
        assert any(_under_two(c) for c in before)
        # Every hash under ``## one`` is matched by a byte-identical one under
        # ``## two`` — the shape the pre-fix deletion test could not see.
        assert {c.content_hash for c in before if _under_two(c)} == {
            c.content_hash for c in before if not _under_two(c)
        }

        md_path.write_text(one, encoding="utf-8")
        expected = len(components.index_engine.chunk_content(md_path, one))
        stats = await components.index_engine.index_file(md_path, force=force)

        after = await components.storage.list_chunks_by_source(md_path)
        assert len(after) == expected, (
            f"collapsing identical sections should drop the surplus rows; "
            f"got {len(after)} rows, expected {expected}"
        )
        assert not any(_under_two(c) for c in after), (
            "a row under the removed heading survived the re-index"
        )
        assert stats.deleted_chunks == len(before) - expected

    async def test_collapsing_identical_sections_deletes_orphan_rows(self, components, memory_dir):
        await self._assert_collapse_leaves_no_orphans(components, memory_dir, force=False)

    async def test_force_reindex_clears_collapsed_duplicates(self, components, memory_dir):
        await self._assert_collapse_leaves_no_orphans(components, memory_dir, force=True)

    @staticmethod
    def _tagged(tag: str) -> str:
        body = "tag drift body sentence here. " * 20 + "\n"
        return f"# t\n\n## s\n\n> tags: [{tag}]\n\n{body}"

    async def test_tag_blockquote_edit_lands_without_re_embedding(self, components, memory_dir):
        """Editing ``> tags: [...]`` alone must reach the DB (#2124).

        The blockquote is stripped from the chunk text, so neither the content
        hash nor the heading hierarchy moves and a plain re-index used to call
        the chunk unchanged — leaving ``mem_search(tag_filter=...)`` reading
        tags the file no longer carried. The row must now be re-tagged in
        place: same id, no embedding call, vector untouched.
        """
        md_path = memory_dir / "tagged.md"
        md_path.write_text(self._tagged("alpha"), encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        before = await components.storage.list_chunks_by_source(md_path)
        assert [tuple(c.metadata.tags) for c in before] == [("alpha",)]
        embed_calls = mock_embedder.embed_texts.call_count

        md_path.write_text(self._tagged("bravo"), encoding="utf-8")
        stats = await components.index_engine.index_file(md_path)

        after = await components.storage.list_chunks_by_source(md_path)
        assert [tuple(c.metadata.tags) for c in after] == [("bravo",)]
        assert [c.id for c in after] == [c.id for c in before], "the row must keep its id"
        assert mock_embedder.embed_texts.call_count == embed_calls, (
            "a metadata-only edit must not re-embed"
        )
        assert after[0].updated_at == before[0].updated_at, (
            "updated_at is not a re-index watermark and must not move here"
        )
        # Counted as skipped: nothing was embedded, and the summary counters
        # are a documented parse target.
        assert (stats.indexed_chunks, stats.skipped_chunks, stats.deleted_chunks) == (0, 1, 0)

    async def test_repeated_tag_sync_is_a_no_op(self, components, memory_dir):
        """The second run must not rewrite anything — no churn on every index."""
        md_path = memory_dir / "tagged_noop.md"
        md_path.write_text(self._tagged("alpha"), encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        md_path.write_text(self._tagged("bravo"), encoding="utf-8")
        await components.index_engine.index_file(md_path)

        assert (
            await components.storage.update_chunk_metadata(
                await components.storage.list_chunks_by_source(md_path)
            )
            == 0
        )
        stats = await components.index_engine.index_file(md_path)
        assert (stats.indexed_chunks, stats.skipped_chunks, stats.deleted_chunks) == (0, 1, 0)
        after = await components.storage.list_chunks_by_source(md_path)
        assert [tuple(c.metadata.tags) for c in after] == [("bravo",)]

    @staticmethod
    def _dated(valid_to: str) -> str:
        a = "alpha section body sentence here. " * 100 + "\n"
        b = "beta section body sentence here. " * 100 + "\n"
        return f"---\nvalid_to: {valid_to}\n---\n\n# t\n\n## a\n\n{a}\n## b\n\n{b}"

    async def test_frontmatter_validity_edit_reaches_every_chunk(self, components, memory_dir):
        """The window is file-level, so every chunk must follow it (#2140).

        Only the chunk that carries the frontmatter changes text, so before the
        fix a plain re-index refreshed that one row and left the rest of the
        file filtered by a window it no longer declared.
        """
        md_path = memory_dir / "dated.md"
        md_path.write_text(self._dated("2030-01-01"), encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        before = await components.storage.list_chunks_by_source(md_path)
        assert len(before) > 2, "fixture must produce several chunks"
        assert len({c.metadata.valid_to_unix for c in before}) == 1

        md_path.write_text(self._dated("2040-01-01"), encoding="utf-8")
        await components.index_engine.index_file(md_path)

        after = await components.storage.list_chunks_by_source(md_path)
        assert len({c.metadata.valid_to_unix for c in after}) == 1, (
            "every chunk must carry the same window; a split means rows were left behind"
        )
        assert after[0].metadata.valid_to_unix != before[0].metadata.valid_to_unix
        # Exactly one row changes text — the chunk holding the frontmatter — so
        # it is replaced. Every other row keeps its identity: those took the
        # cheap metadata path rather than being rewritten.
        assert len({c.id for c in before} - {c.id for c in after}) == 1

    async def test_validity_edit_does_not_re_embed_untouched_sections(self, components, memory_dir):
        md_path = memory_dir / "dated_embed.md"
        md_path.write_text(self._dated("2030-01-01"), encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        chunk_count = len(await components.storage.list_chunks_by_source(md_path))
        md_path.write_text(self._dated("2040-01-01"), encoding="utf-8")
        stats = await components.index_engine.index_file(md_path)

        # Only the frontmatter-bearing chunk changes text; the rest ride the
        # cheap metadata path.
        assert stats.indexed_chunks == 1
        assert stats.skipped_chunks == chunk_count - 1
        embedded = mock_embedder.embed_texts.await_args.args[0]
        assert len(embedded) == 1, "untouched sections must not be re-embedded"

    async def test_forced_reindex_still_carries_fresh_tags(self, components, memory_dir):
        """The documented ``--force`` workaround keeps working after the fix."""
        md_path = memory_dir / "tagged_force.md"
        md_path.write_text(self._tagged("alpha"), encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        md_path.write_text(self._tagged("bravo"), encoding="utf-8")
        stats = await components.index_engine.index_file(md_path, force=True)

        after = await components.storage.list_chunks_by_source(md_path)
        assert [tuple(c.metadata.tags) for c in after] == [("bravo",)]
        assert stats.indexed_chunks == 1, "force re-embeds rather than taking the cheap path"

    async def test_dim_zero_with_real_model_aborts(self, components, memory_dir):
        """Misconfigured embedder (dim=0, non-noop model) must abort instead
        of silently producing BM25-only chunks.

        Production scenario: ONNX/Ollama provider's init throws on the
        first call but downstream code never propagates the exception,
        so the engine sees an embedder reporting ``dimension == 0`` even
        though config asked for a real model. Without this guard the
        chunks land in ``chunks`` + ``chunks_fts`` while ``chunks_vec``
        stays empty, and the user gets BM25-only retrieval with no log
        line explaining why.
        """
        md_path = memory_dir / "abort.md"
        md_path.write_text(
            "# Abort\n\nShould not be indexed under misconfigured embedder.\n",
            encoding="utf-8",
        )

        misconfigured = AsyncMock()
        misconfigured.dimension = 0
        misconfigured.model_name = "bge-m3"  # not the "none" opt-in
        components.index_engine._embedder = misconfigured

        stats = await components.index_engine.index_file(md_path)

        # IndexingStats normalises per-file dicts; the engine reports
        # zero indexed and surfaces the abort message in errors.
        assert stats.indexed_chunks == 0
        assert stats.skipped_chunks > 0
        assert stats.errors, "abort must populate IndexingStats.errors"
        joined = " ".join(stats.errors)
        assert "dimension=0" in joined
        assert "bge-m3" in joined
        assert "BM25-only" in joined

        # And nothing should have actually landed in storage — the abort
        # is upstream of the transaction so chunks + chunks_vec stay
        # consistent (both empty for this file).
        chunks_after = await components.storage.list_chunks_by_source(md_path)
        assert chunks_after == []

    async def test_dim_zero_with_noop_provider_indexes_silently(self, components, memory_dir):
        """``embedding.provider == "none"`` is the explicit BM25-only path
        and must continue to index normally — the abort only fires for
        unintended dim=0 from a real-model embedder.
        """
        md_path = memory_dir / "noop.md"
        md_path.write_text("# Noop\n\nIntentional BM25-only.\n", encoding="utf-8")

        from memtomem.embedding.noop import NoopEmbedder

        components.index_engine._embedder = NoopEmbedder()

        stats = await components.index_engine.index_file(md_path)

        assert stats.indexed_chunks > 0, stats.errors
        assert not stats.errors
        chunks_after = await components.storage.list_chunks_by_source(md_path)
        assert len(chunks_after) >= 1


# ===========================================================================
# 8. index_path — directory indexing
# ===========================================================================


class TestIndexPath:
    """Integration tests for index_path with mocked embedder."""

    async def test_index_multiple_files(self, components, memory_dir):
        """Indexing a directory should process all supported files."""
        (memory_dir / "file1.md").write_text("# File 1\n\nContent one.\n", encoding="utf-8")
        (memory_dir / "file2.md").write_text("# File 2\n\nContent two.\n", encoding="utf-8")
        (memory_dir / "file3.json").write_text(
            '{"key": "value", "nested": {"a": 1}}', encoding="utf-8"
        )

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_path(memory_dir, recursive=True)

        assert stats.total_files >= 2  # at least md files
        assert stats.total_chunks > 0
        assert stats.indexed_chunks > 0

    async def test_index_path_nonexistent(self, components, tmp_path):
        """Non-existent path returns zeroed stats."""
        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        fake = tmp_path / "nonexistent"
        stats = await components.index_engine.index_path(fake)
        assert stats.total_files == 0
        assert stats.total_chunks == 0

    async def test_index_path_stats_correct(self, components, memory_dir):
        """Stats should accurately reflect total files and chunks."""
        (memory_dir / "only.md").write_text("# Only\n\nSingle file.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_path(memory_dir)
        assert stats.total_files == 1
        assert stats.indexed_chunks == stats.total_chunks
        assert stats.skipped_chunks == 0
        assert stats.duration_ms > 0


# ===========================================================================
# 8.a Embedding concurrency — dedicated semaphore + preferred_concurrency hint
# ===========================================================================


class _ConcurrencyRecordingEmbedder:
    """Records peak concurrent ``embed_texts`` calls — pins the #1783
    embedding semaphore. The ``sleep`` forces overlap to be observable:
    without a gate, concurrently indexed files pile up inside it."""

    def __init__(self, dim: int = 1024) -> None:  # matches the fixture DB's dimension
        self._dim = dim
        self._inflight = 0
        self.peak = 0
        self.calls = 0

    @property
    def dimension(self) -> int:
        return self._dim

    @property
    def model_name(self) -> str:
        return "fake-concurrency"

    async def embed_texts(self, texts, *, on_progress=None):
        self.calls += 1
        self._inflight += 1
        self.peak = max(self.peak, self._inflight)
        try:
            await asyncio.sleep(0.02)
        finally:
            self._inflight -= 1
        return [[0.0] * self._dim for _ in texts]

    async def embed_query(self, query: str):
        return [0.0] * self._dim

    async def close(self) -> None:
        pass


class _ContextRecordingEmbedder(_ConcurrencyRecordingEmbedder):
    supports_input_context = True

    def __init__(self, dim: int = 1024) -> None:
        super().__init__(dim)
        self.context_calls: list[tuple[str | None, list[int] | None, int]] = []

    async def embed_texts(
        self,
        texts,
        *,
        on_progress=None,
        source_path=None,
        chunk_indices=None,
    ):
        self.context_calls.append(
            (source_path, list(chunk_indices) if chunk_indices is not None else None, len(texts))
        )
        return [[0.0] * self._dim for _ in texts]


class _LegacyOnnxSignatureEmbedder(_ConcurrencyRecordingEmbedder):
    # Mirrors an out-of-tree subclass that inherits OnnxEmbedder's capability
    # flag but still overrides the pre-context method signature.
    supports_input_context = True


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privileges on Windows")
class TestBulkSymlinkedLeaf:
    """#2105: routing the bulk fan-out through ``_index_file_locked`` must not
    change which path the per-file work sees.

    The sidecar has to be keyed on the *resolved* path — one physical file,
    one ``.lock``, so a CRUD span on the target and a bulk run reached through
    an alias contend — but ``_index_file`` must keep receiving the path the
    walk discovered, because namespace rules pattern-match that path
    (``_resolve_namespace_directed``). Resolving the leaf
    before handing it over would silently match the target's rules instead of
    the alias's, including under ``--reassign-namespaces``.

    Storage identity is a separate axis and already canonical either way:
    ``storage.sqlite_helpers.norm_path`` resolves ``source_file`` on write.
    """

    async def test_alias_uses_the_canonical_target_namespace_rule_and_lock(
        self, components, memory_dir, monkeypatch, tmp_path
    ):
        # Target outside the memory dir, so the walk discovers only the alias.
        target = tmp_path / "outside" / "target.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Target\n\nContent.\n", encoding="utf-8")
        alias = memory_dir / "alias.md"
        alias.symlink_to(target)

        engine = components.index_engine
        # Matches the alias's location only — the target's dir is not covered.
        _install_rules(
            engine,
            [NamespacePolicyRule(path_glob=f"{memory_dir.as_posix()}/**", namespace="by-alias")],
        )

        lock_paths: list[Path] = []
        detached_for: list[Path] = []
        real = atomic_mod.async_noncreating_file_lock
        real_detached = atomic_mod.async_detached_source_lock

        @contextlib.asynccontextmanager
        async def spy(lock_path, *, timeout):
            lock_paths.append(Path(lock_path))
            async with real(lock_path, timeout=timeout) as held:
                yield held

        @contextlib.asynccontextmanager
        async def spy_detached(data_path, *, timeout):
            detached_for.append(Path(data_path))
            async with real_detached(data_path, timeout=timeout):
                yield

        monkeypatch.setattr(atomic_mod, "async_noncreating_file_lock", spy)
        monkeypatch.setattr(atomic_mod, "async_detached_source_lock", spy_detached)
        stats = await engine.index_path(memory_dir, recursive=True)

        assert not stats.errors
        assert stats.applied_namespaces == (None,), (
            "a symlink alias must not select a weaker policy than its canonical target: "
            f"{stats.applied_namespaces}"
        )
        # ...while the lock is the target's: one physical file, one lock. The
        # target is outside every index root, so that lock is the detached one
        # and no sidecar is created beside it.
        key = atomic_mod.detached_source_lock_key
        assert [key(p) for p in detached_for] == [key(target)], (
            f"the lock must be keyed on the resolved path: {detached_for}"
        )
        assert lock_paths == []
        assert not (target.parent / ".target.md.lock").exists()


class TestEmbedConcurrency:
    """#1783: bulk ``index_path`` used to run up to 8 files' ``embed_texts``
    concurrently (the file-level semaphore was the only gate), multiplying
    peak inference memory for local CPU providers. Embedding now queues on
    a dedicated semaphore sized from the provider's optional
    ``preferred_concurrency`` hint.
    """

    @staticmethod
    def _write_files(memory_dir: Path, n: int) -> None:
        for i in range(n):
            (memory_dir / f"file{i}.md").write_text(
                f"# File {i}\n\nContent number {i}.\n", encoding="utf-8"
            )

    async def test_hint_of_one_serializes_embedding_but_not_files(self, components, memory_dir):
        """A provider advertising ``preferred_concurrency = 1`` (the ONNX
        default) gets strictly serialized embeds while all files still index.

        Also pins the *decouple* half of the contract: file pipelines must
        still overlap (they queue at the embed semaphore, not at the file
        semaphore), so ``peak == 1`` can't be satisfied by accidentally
        serializing whole files or widening the embed gate around the full
        ``_index_file`` pipeline."""
        self._write_files(memory_dir, 6)
        engine = components.index_engine
        embedder = _ConcurrencyRecordingEmbedder()
        embedder.preferred_concurrency = 1
        engine._embedder = embedder

        files_inflight = {"now": 0, "peak": 0}
        original_index_file = engine._index_file

        async def tracking_index_file(*args, **kwargs):
            files_inflight["now"] += 1
            files_inflight["peak"] = max(files_inflight["peak"], files_inflight["now"])
            try:
                return await original_index_file(*args, **kwargs)
            finally:
                files_inflight["now"] -= 1

        engine._index_file = tracking_index_file

        stats = await engine.index_path(memory_dir, recursive=True)

        assert stats.total_files == 6
        assert stats.indexed_chunks > 0
        assert not stats.errors
        assert embedder.calls == 6
        assert embedder.peak == 1
        # While one file embeds, the others sit inside their own _index_file
        # (queued at the embed gate) — multiple pipelines in flight at once.
        assert files_inflight["peak"] >= 2

    async def test_hint_of_one_holds_across_entry_points(self, components, memory_dir):
        """The embedding cap is engine-wide, not per run (#2105).

        With the run-wide ``_index_lock`` gone, a bulk ``index_path`` can run
        beside an ``index_file`` call. A per-run semaphore would give each of
        them its own budget and double the #1783 ceiling, so
        ``_index_file_locked`` applies one engine-scoped semaphore on every
        path. ``peak == 1`` is only reachable if both share it.
        """
        sub = memory_dir / "sub"
        sub.mkdir()
        self._write_files(sub, 4)
        solo = memory_dir / "solo.md"
        solo.write_text("# Solo\n\nContent.\n", encoding="utf-8")

        engine = components.index_engine
        embedder = _ConcurrencyRecordingEmbedder()
        embedder.preferred_concurrency = 1
        engine._embedder = embedder

        bulk, single = await asyncio.gather(
            engine.index_path(sub, recursive=True),
            engine.index_file(solo),
        )

        assert bulk.total_files == 4
        assert single.total_files == 1
        assert embedder.calls == 5
        assert embedder.peak == 1

    async def test_file_concurrency_cap_holds_across_overlapping_runs(self, components, memory_dir):
        """Same for the file-pipeline cap: two ``index_path`` runs can now
        overlap (#2105), and a per-run ``Semaphore(_FILE_CONCURRENCY)`` would
        let ``2 x _FILE_CONCURRENCY`` pipelines — and their post-write summary
        calls — run at once."""
        one = memory_dir / "one"
        two = memory_dir / "two"
        one.mkdir()
        two.mkdir()
        self._write_files(one, 8)
        self._write_files(two, 8)

        engine = components.index_engine
        engine._embedder = _ConcurrencyRecordingEmbedder()

        inflight = {"now": 0, "peak": 0}
        original = engine._index_file

        async def tracking(*args, **kwargs):
            inflight["now"] += 1
            inflight["peak"] = max(inflight["peak"], inflight["now"])
            try:
                return await original(*args, **kwargs)
            finally:
                inflight["now"] -= 1

        engine._index_file = tracking

        solo = memory_dir / "solo.md"
        solo.write_text("# Solo\n\nContent.\n", encoding="utf-8")

        # Bulk + bulk + a single-file call: each of these takes its slot from
        # the same engine-wide semaphore, so their sum is capped. (A
        # ``lock_held=True`` CRUD reindex is the one bounded exception — see
        # ``test_lock_held_reindex_is_not_starved_by_a_saturated_semaphore``.)
        await asyncio.gather(
            engine.index_path(one, recursive=True),
            engine.index_path(two, recursive=True),
            engine.index_file(solo),
        )

        assert inflight["peak"] <= _FILE_CONCURRENCY, (
            f"overlapping runs exceeded the engine-wide file cap: {inflight['peak']}"
        )
        assert inflight["peak"] >= 2, "the cap must not have serialized the runs"

    async def test_absent_hint_preserves_overlap(self, components, memory_dir):
        """No ``preferred_concurrency`` attribute → default = file-level cap,
        so embeds still overlap (pre-#1783 behavior for unknown providers).
        ``>= 2`` (not == 8) keeps the assertion robust on slow CI runners."""
        self._write_files(memory_dir, 6)
        embedder = _ConcurrencyRecordingEmbedder()
        components.index_engine._embedder = embedder

        stats = await components.index_engine.index_path(memory_dir, recursive=True)

        assert stats.total_files == 6
        assert embedder.calls == 6
        assert embedder.peak >= 2

    async def test_zero_hint_clamps_to_one_without_deadlock(self, components, memory_dir):
        """A pathological ``preferred_concurrency = 0`` must clamp to 1 —
        a Semaphore(0) would deadlock the whole run."""
        self._write_files(memory_dir, 3)
        embedder = _ConcurrencyRecordingEmbedder()
        embedder.preferred_concurrency = 0
        components.index_engine._embedder = embedder

        stats = await asyncio.wait_for(
            components.index_engine.index_path(memory_dir, recursive=True), timeout=30
        )

        assert stats.total_files == 3
        assert embedder.calls == 3
        assert embedder.peak == 1

    async def test_bare_asyncmock_embedder_still_indexes(self, components, memory_dir):
        """A bare ``AsyncMock`` embedder auto-creates ``preferred_concurrency``
        as a child Mock; the hint resolution must treat that as "no hint"
        instead of feeding a Mock into ``min()`` (regression pin for the
        existing AsyncMock test pattern in this file)."""
        self._write_files(memory_dir, 2)
        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        stats = await components.index_engine.index_path(memory_dir, recursive=True)

        assert stats.total_files == 2
        assert stats.indexed_chunks > 0
        assert not stats.errors

    async def test_opted_in_provider_receives_source_and_full_chunk_positions(
        self, components, memory_dir
    ):
        path = memory_dir / "context.md"
        path.write_text(
            "\n\n".join(
                f"# Section {index}\n\n" + (f"content-{index} " * 120) for index in range(1, 4)
            ),
            encoding="utf-8",
        )
        embedder = _ContextRecordingEmbedder()
        components.index_engine._embedder = embedder

        result = await components.index_engine.index_file(path)

        assert not result.errors
        assert len(embedder.context_calls) == 1
        source_path, chunk_indices, text_count = embedder.context_calls[0]
        assert source_path == str(path)
        assert chunk_indices == list(range(1, text_count + 1))
        assert text_count >= 2

    async def test_mock_capability_does_not_change_legacy_signature(self, components, memory_dir):
        path = memory_dir / "legacy.md"
        path.write_text("# Legacy\n\nContent.\n", encoding="utf-8")
        embedder = _ConcurrencyRecordingEmbedder()
        embedder.supports_input_context = MagicMock()
        components.index_engine._embedder = embedder

        result = await components.index_engine.index_file(path)

        assert not result.errors
        assert embedder.calls == 1

    async def test_inherited_capability_with_legacy_signature_stays_compatible(
        self, components, memory_dir
    ):
        path = memory_dir / "legacy-subclass.md"
        path.write_text("# Legacy subclass\n\nContent.\n", encoding="utf-8")
        embedder = _LegacyOnnxSignatureEmbedder()
        components.index_engine._embedder = embedder

        result = await components.index_engine.index_file(path)

        assert not result.errors
        assert embedder.calls == 1

    async def test_embedding_policy_mismatch_blocks_index_writes(self, components, memory_dir):
        path = memory_dir / "policy-mismatch.md"
        path.write_text("# Must not index\n\nContent.\n", encoding="utf-8")
        components.storage._policy_mismatch = (
            "onnx:v1:max_sequence_tokens=0",
            "onnx:v1:max_sequence_tokens=1024",
            0,
            1024,
        )
        try:
            result = await components.index_engine.index_file(path)
        finally:
            components.storage.clear_embedding_mismatch()

        assert result.indexed_chunks == 0
        assert any("indexing is disabled" in error for error in result.errors)

    async def test_bulk_policy_mismatch_deduplicates_errors(self, components, memory_dir):
        for name in ("one.md", "two.md"):
            (memory_dir / name).write_text(f"# {name}\n\nContent.\n", encoding="utf-8")
        components.storage._policy_mismatch = (
            "onnx:v1:max_sequence_tokens=0",
            "onnx:v1:max_sequence_tokens=1024",
            0,
            1024,
        )
        try:
            result = await components.index_engine.index_path(memory_dir)
        finally:
            components.storage.clear_embedding_mismatch()

        assert result.indexed_chunks == 0
        assert len(result.errors) == 1
        assert "indexing is disabled" in result.errors[0]

    def test_resolve_embed_limit_validation(self):
        """Direct unit pins for ``_resolve_embed_limit`` — the integration
        tests can't prove the upper clamp because the file-level semaphore
        already caps observable concurrency at ``_FILE_CONCURRENCY``."""

        class _Hinted:
            def __init__(self, value):
                self.preferred_concurrency = value

        class _NoHint:
            pass

        assert _resolve_embed_limit(_Hinted(1)) == 1
        assert _resolve_embed_limit(_Hinted(3)) == 3
        assert _resolve_embed_limit(_Hinted(0)) == 1  # lower clamp
        assert _resolve_embed_limit(_Hinted(-5)) == 1  # lower clamp
        assert _resolve_embed_limit(_Hinted(99)) == _FILE_CONCURRENCY  # upper clamp
        assert _resolve_embed_limit(_NoHint()) == _FILE_CONCURRENCY  # absent
        assert _resolve_embed_limit(_Hinted(True)) == _FILE_CONCURRENCY  # bool rejected
        assert _resolve_embed_limit(_Hinted("2")) == _FILE_CONCURRENCY  # non-int rejected
        assert _resolve_embed_limit(AsyncMock()) == _FILE_CONCURRENCY  # Mock auto-attr


# ===========================================================================
# 9. Incremental indexing — changed content
# ===========================================================================


class TestIncrementalIndexing:
    """Tests for incremental indexing: only changed content re-embedded."""

    async def test_modify_adds_new_chunks(self, components, memory_dir):
        """Modifying a file should re-embed only new/changed chunks."""
        md_path = memory_dir / "evolving.md"
        md_path.write_text("# Section 1\n\nOriginal content.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        # First index
        await components.index_engine.index_file(md_path)
        first_embed_count = mock_embedder.embed_texts.call_count

        # Modify the file — add a new section
        md_path.write_text(
            "# Section 1\n\nOriginal content.\n\n# Section 2\n\nBrand new section.\n",
            encoding="utf-8",
        )

        stats2 = await components.index_engine.index_file(md_path)
        # Should have new indexed chunks for the changed/added content
        assert stats2.indexed_chunks > 0
        # embed_texts should have been called again
        assert mock_embedder.embed_texts.call_count > first_embed_count

    async def test_heading_only_rename_refreshes_retrieval_state(self, components, memory_dir):
        """A body-hash match with a new heading must refresh FTS and embedding."""
        md_path = memory_dir / "heading_rename.md"
        body = "The body remains byte-for-byte stable across the rename."
        md_path.write_text(f"# OldHeadingZeta\n\n{body}\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        before = await components.storage.list_chunks_by_source(md_path)
        assert len(before) == 1
        original_id = before[0].id
        first_embed_count = mock_embedder.embed_texts.call_count
        assert await components.storage.bm25_search("OldHeadingZeta", top_k=5)

        md_path.write_text(f"# NewHeadingTheta\n\n{body}\n", encoding="utf-8")
        stats = await components.index_engine.index_file(md_path)

        after = await components.storage.list_chunks_by_source(md_path)
        assert len(after) == 1
        assert after[0].id == original_id
        assert after[0].metadata.heading_hierarchy == ("# NewHeadingTheta",)
        assert stats.indexed_chunks == 1
        assert mock_embedder.embed_texts.call_count == first_embed_count + 1
        embedded_texts = mock_embedder.embed_texts.call_args.args[0]
        assert "NewHeadingTheta" in embedded_texts[0]
        assert not await components.storage.bm25_search("OldHeadingZeta", top_k=5)
        new_results = await components.storage.bm25_search("NewHeadingTheta", top_k=5)
        assert [result.chunk.id for result in new_results] == [original_id]

    async def test_delete_section_removes_chunks(self, components, memory_dir):
        """Removing a section should delete its chunks."""
        md_path = memory_dir / "shrinking.md"
        md_path.write_text("# Keep\n\nKeep this.\n\n# Remove\n\nRemove this.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        hashes_before = await components.storage.get_chunk_hashes(md_path)

        # Remove the second section
        md_path.write_text("# Keep\n\nKeep this.\n", encoding="utf-8")
        stats = await components.index_engine.index_file(md_path)

        hashes_after = await components.storage.get_chunk_hashes(md_path)
        # Fewer chunk hashes after removal
        assert len(hashes_after) <= len(hashes_before)
        assert stats.deleted_chunks > 0

    async def test_empty_file_clears_chunks(self, components, memory_dir):
        """Overwriting a file with empty content should delete all its chunks."""
        md_path = memory_dir / "clearme.md"
        md_path.write_text("# Content\n\nSome data.\n", encoding="utf-8")

        mock_embedder = AsyncMock()
        mock_embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * 1024 for _ in texts]
        )
        mock_embedder.dimension = 1024
        components.index_engine._embedder = mock_embedder

        await components.index_engine.index_file(md_path)
        hashes = await components.storage.get_chunk_hashes(md_path)
        assert len(hashes) > 0

        # Clear the file
        md_path.write_text("", encoding="utf-8")
        await components.index_engine.index_file(md_path)

        hashes_after = await components.storage.get_chunk_hashes(md_path)
        assert len(hashes_after) == 0


# ===========================================================================
# 10. FileWatcher — basic construction
# ===========================================================================


class TestFileWatcher:
    """Basic tests for FileWatcher initialization."""

    def test_can_create_watcher(self, components):
        """FileWatcher can be instantiated without errors."""
        from memtomem.indexing.watcher import FileWatcher

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=500,
        )
        assert watcher._debounce_s == 0.5
        assert watcher._observer is None
        assert watcher._task is None

    def test_watcher_custom_debounce(self, components):
        """FileWatcher accepts custom debounce_ms."""
        from memtomem.indexing.watcher import FileWatcher

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=2000,
        )
        assert watcher._debounce_s == 2.0

    async def test_reconfigure_reconciles_added_and_removed_roots(self, components, tmp_path):
        from memtomem.config import IndexingConfig
        from memtomem.indexing.watcher import FileWatcher

        old_root = tmp_path / "old"
        new_root = tmp_path / "new"
        old_root.mkdir()
        new_root.mkdir()
        watcher = FileWatcher(components.index_engine, IndexingConfig(memory_dirs=[old_root]))
        observer = MagicMock()
        old_watch = object()
        new_watch = object()
        observer.schedule.return_value = new_watch
        handler = MagicMock()
        watcher._observer = observer
        watcher._handler = handler
        watcher._watches = {str(old_root.resolve()): old_watch}

        config = IndexingConfig(memory_dirs=[new_root], supported_extensions=frozenset({".md"}))
        await watcher.reconfigure(config)

        observer.schedule.assert_called_once_with(handler, str(new_root.resolve()), recursive=True)
        observer.unschedule.assert_called_once_with(old_watch)
        assert watcher._watches == {str(new_root.resolve()): new_watch}
        assert handler._supported == frozenset({".md"})
        assert watcher._config is config

    async def test_reconfigure_rolls_back_added_root_when_removal_fails(self, components, tmp_path):
        from memtomem.config import IndexingConfig
        from memtomem.indexing.watcher import FileWatcher

        old_root = tmp_path / "old"
        new_root = tmp_path / "new"
        old_root.mkdir()
        new_root.mkdir()
        original_config = IndexingConfig(memory_dirs=[old_root])
        watcher = FileWatcher(components.index_engine, original_config)
        observer = MagicMock()
        old_watch = object()
        new_watch = object()
        observer.schedule.return_value = new_watch
        observer.unschedule.side_effect = [RuntimeError("remove failed"), None]
        handler = MagicMock()
        watcher._observer = observer
        watcher._handler = handler
        watcher._watches = {str(old_root.resolve()): old_watch}

        with pytest.raises(RuntimeError, match="remove failed"):
            await watcher.reconfigure(IndexingConfig(memory_dirs=[new_root]))

        assert watcher._watches == {str(old_root.resolve()): old_watch}
        assert observer.unschedule.call_args_list[1].args == (new_watch,)
        assert watcher._config is original_config

    async def test_reconfigure_replaces_observer_when_backend_changes(self, components, tmp_path):
        from memtomem.config import IndexingConfig
        from memtomem.indexing import watcher as watcher_module
        from memtomem.indexing.watcher import FileWatcher

        first = tmp_path / "first"
        second = tmp_path / "second"
        first.mkdir()
        second.mkdir()
        original_config = IndexingConfig(
            memory_dirs=[first],
            watcher_backend="native",
        )
        watcher = FileWatcher(components.index_engine, original_config)
        old_observer = MagicMock(name="native_observer")
        old_watch = object()
        handler = MagicMock()
        watcher._observer = old_observer
        watcher._observer_backend = "native"
        watcher._handler = handler
        watcher._watches = {str(first.resolve()): old_watch}

        replacement = MagicMock(name="polling_observer")
        replacement_watches = [object(), object()]
        replacement.schedule.side_effect = replacement_watches
        new_config = IndexingConfig(
            memory_dirs=[first, second],
            watcher_backend="polling",
            supported_extensions=frozenset({".md", ".rst"}),
        )

        with patch.object(watcher_module, "_create_observer", return_value=replacement):
            await watcher.reconfigure(new_config)

        assert replacement.schedule.call_args_list == [
            ((handler, str(first.resolve())), {"recursive": True}),
            ((handler, str(second.resolve())), {"recursive": True}),
        ]
        replacement.start.assert_called_once_with()
        old_observer.stop.assert_called_once_with()
        old_observer.join.assert_called_once_with()
        assert watcher._observer is replacement
        assert watcher._observer_backend == "polling"
        assert watcher._watches == dict(
            zip((str(first.resolve()), str(second.resolve())), replacement_watches)
        )
        assert handler._supported == frozenset({".md", ".rst"})
        assert watcher._config is new_config

    async def test_backend_replacement_failure_keeps_running_observer(self, components, tmp_path):
        from memtomem.config import IndexingConfig
        from memtomem.indexing import watcher as watcher_module
        from memtomem.indexing.watcher import FileWatcher

        root = tmp_path / "root"
        root.mkdir()
        original_config = IndexingConfig(
            memory_dirs=[root],
            watcher_backend="native",
        )
        watcher = FileWatcher(components.index_engine, original_config)
        old_observer = MagicMock(name="native_observer")
        old_watch = object()
        handler = MagicMock()
        watcher._observer = old_observer
        watcher._observer_backend = "native"
        watcher._handler = handler
        watcher._watches = {str(root.resolve()): old_watch}

        replacement = MagicMock(name="polling_observer")
        replacement.start.side_effect = RuntimeError("start failed")
        replacement.is_alive.return_value = True
        new_config = IndexingConfig(memory_dirs=[root], watcher_backend="polling")

        with (
            patch.object(watcher_module, "_create_observer", return_value=replacement),
            pytest.raises(RuntimeError, match="start failed"),
        ):
            await watcher.reconfigure(new_config)

        replacement.stop.assert_called_once_with()
        replacement.join.assert_called_once_with()
        old_observer.stop.assert_not_called()
        assert watcher._observer is old_observer
        assert watcher._observer_backend == "native"
        assert watcher._watches == {str(root.resolve()): old_watch}
        assert watcher._config is original_config

    async def test_startup_backfill_default_off_skips_walk(self, components, memory_dir):
        """``startup_backfill`` defaults to False — guards against the
        PR #295 silent-CPU-block regression. An unset flag MUST NOT
        trigger a walk even when memory_dirs contain unindexed files;
        users opt in explicitly via the wizard or by editing the config.
        """
        from memtomem.indexing.watcher import FileWatcher

        (memory_dir / "unindexed.md").write_text("# never indexed\n", encoding="utf-8")
        assert components.config.indexing.startup_backfill is False, (
            "default must stay False; a True default reintroduces PR #295"
        )

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=100,
        )
        try:
            await watcher.start()
            assert watcher._backfill_task is None
        finally:
            await watcher.stop()

    async def test_startup_backfill_indexes_preexisting_files_when_enabled(
        self, components, memory_dir
    ):
        """When the user opts in via ``startup_backfill=True``, pre-
        existing files get indexed. The watchdog observer only fires on
        change events from the moment it's scheduled, so without this
        opt-in path files that landed before ``start()`` stay invisible
        until manual reindex.
        """
        from memtomem.indexing.watcher import FileWatcher

        md = memory_dir / "preexisting.md"
        md.write_text(
            "# preexisting\n\ncontent that landed before the watcher started\n",
            encoding="utf-8",
        )
        components.config.indexing.startup_backfill = True

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=100,
        )
        try:
            await watcher.start()
            assert watcher._backfill_task is not None
            await watcher._backfill_task
        finally:
            await watcher.stop()

        hashes = await components.storage.get_chunk_hashes(md)
        assert len(hashes) > 0, "opt-in backfill should have indexed the pre-existing file"

    async def test_startup_backfill_logs_walk_progress(self, components, memory_dir, caplog):
        """Opt-in backfill emits a 'walking N memory_dir(s)' line at
        start and a 'complete: M new chunks indexed' line at end.
        Without these the only backfill log was a per-dir summary that
        only fires when something was actually indexed — quiet logs
        on a slow embedder look identical to a hung server, exactly
        the UX failure mode the PR #295 silent startup scan caused.
        """
        import logging

        from memtomem.indexing.watcher import FileWatcher

        (memory_dir / "x.md").write_text("# x", encoding="utf-8")
        components.config.indexing.startup_backfill = True

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=100,
        )
        try:
            with caplog.at_level(logging.INFO, logger="memtomem.indexing.watcher"):
                await watcher.start()
                assert watcher._backfill_task is not None
                await watcher._backfill_task
        finally:
            await watcher.stop()

        msgs = [r.message for r in caplog.records]
        assert any("Startup backfill: walking" in m for m in msgs), msgs
        assert any("Startup backfill complete" in m for m in msgs), msgs

    async def test_startup_backfill_idempotent_on_unchanged_files(self, components, memory_dir):
        """Opt-in backfill on every startup is bounded by changed-file
        count. Content-hash dedup in ``IndexEngine`` makes already-
        indexed files no-ops, so a second backfill produces the same
        chunk count rather than duplicating — users who flip the flag
        don't pay the full embed cost on every restart.
        """
        from memtomem.indexing.watcher import FileWatcher

        md = memory_dir / "stable.md"
        md.write_text("# stable\n\nno changes between runs\n", encoding="utf-8")
        components.config.indexing.startup_backfill = True

        async def _run_one_backfill() -> int:
            w = FileWatcher(
                index_engine=components.index_engine,
                config=components.config.indexing,
                debounce_ms=100,
            )
            try:
                await w.start()
                assert w._backfill_task is not None
                await w._backfill_task
            finally:
                await w.stop()
            return len(await components.storage.get_chunk_hashes(md))

        first = await _run_one_backfill()
        second = await _run_one_backfill()
        assert first > 0
        assert first == second, f"expected backfill idempotent, got {first} -> {second}"

    async def test_startup_backfill_logs_blocked_paths(self, components, memory_dir, caplog):
        """ADR-0006 PR-A follow-up: the backfill's redaction-blocked warning
        logged only a count — ops can't act on a count. It now names the
        blocked file(s) (paths only, never the matched bytes)."""
        import logging

        from memtomem import privacy
        from memtomem.indexing.watcher import FileWatcher

        # Runtime-assembled token shape (mirrors test_index_privacy_block_surfaces).
        secret = "hf" + "_FAKEfake0123456789FAKEfake01234567"
        (memory_dir / "leak.md").write_text(f"# Leak\n\napi token: {secret}\n", encoding="utf-8")
        components.config.indexing.startup_backfill = True

        privacy.reset_for_tests()
        try:
            watcher = FileWatcher(
                index_engine=components.index_engine,
                config=components.config.indexing,
                debounce_ms=100,
            )
            try:
                with caplog.at_level(logging.WARNING, logger="memtomem.indexing.watcher"):
                    await watcher.start()
                    assert watcher._backfill_task is not None
                    await watcher._backfill_task
            finally:
                await watcher.stop()
        finally:
            privacy.reset_for_tests()

        # Filter to the watcher's own backfill line: caplog captures ALL
        # loggers, and the engine emits its own per-file "Indexing blocked by
        # redaction guard for <path>" warning that would satisfy a bare
        # message-substring match even without the watcher change.
        blocked = [
            r.message
            for r in caplog.records
            if r.name == "memtomem.indexing.watcher"
            and r.message.startswith("Startup backfill")
            and "blocked by redaction guard" in r.message
        ]
        assert blocked, [r.message for r in caplog.records]
        assert any("leak.md" in m for m in blocked)
        assert all(secret not in m for m in blocked)

    async def test_startup_backfill_logs_non_redaction_errors(self, components, memory_dir, caplog):
        """Non-redaction per-file failures/skips (binary, too-large) vanished
        from the backfill logs entirely — a walk that skipped files looked
        identical to one that indexed everything. One aggregated warning per
        dir now names them."""
        import logging

        from memtomem.indexing.watcher import FileWatcher

        (memory_dir / "blob.md").write_bytes(b"\x00\x01binary")
        components.config.indexing.startup_backfill = True

        watcher = FileWatcher(
            index_engine=components.index_engine,
            config=components.config.indexing,
            debounce_ms=100,
        )
        try:
            with caplog.at_level(logging.WARNING, logger="memtomem.indexing.watcher"):
                await watcher.start()
                assert watcher._backfill_task is not None
                await watcher._backfill_task
        finally:
            await watcher.stop()

        msgs = [r.message for r in caplog.records]
        assert any("skipped or failed" in m and "binary file detected" in m for m in msgs), msgs

    # -- issue #2021: retryable failures get a bounded per-root re-walk ------
    #
    # ``NamespaceResolutionError`` promises the watcher re-queues instead of
    # dropping; the per-file event path kept that, the startup backfill did
    # not — a prepass failure dropped the whole root for the process lifetime
    # and a mid-run failure was folded into the generic skipped-or-failed
    # line. These tests drive ``_backfill_existing`` with a mock engine so
    # both failure shapes and the retry budget are pinned without a store.

    @staticmethod
    def _backfill_stats(indexed: int = 0, retryable: tuple[str, ...] = ()):
        from memtomem.models import IndexingStats

        return IndexingStats(
            total_files=1,
            total_chunks=indexed,
            indexed_chunks=indexed,
            skipped_chunks=0,
            deleted_chunks=0,
            duration_ms=0.0,
            errors=tuple(retryable),
            retryable_errors=tuple(retryable),
        )

    def _backfill_watcher(self, tmp_path, side_effect):
        from memtomem.config import IndexingConfig
        from memtomem.indexing.watcher import FileWatcher

        engine = MagicMock()
        engine.index_path = AsyncMock(side_effect=side_effect)
        return FileWatcher(engine, IndexingConfig(memory_dirs=[tmp_path])), engine

    @staticmethod
    def _no_real_sleep(monkeypatch) -> list[float]:
        delays: list[float] = []

        async def fake_sleep(s: float) -> None:
            delays.append(s)

        monkeypatch.setattr("memtomem.indexing.watcher.asyncio.sleep", fake_sleep)
        return delays

    async def test_startup_backfill_retries_prepass_namespace_failure(
        self, tmp_path, monkeypatch, caplog
    ):
        """An escaping prepass ``NamespaceResolutionError`` (all-or-nothing,
        nothing written) used to drop the whole root for the process
        lifetime via the generic per-dir handler. It now re-walks the root
        with backoff, and a transient store blip costs a delay, not the
        root."""
        import logging

        from memtomem.errors import NamespaceResolutionError

        delays = self._no_real_sleep(monkeypatch)
        watcher, engine = self._backfill_watcher(
            tmp_path,
            [NamespaceResolutionError("store unavailable"), self._backfill_stats(indexed=3)],
        )

        with caplog.at_level(logging.INFO, logger="memtomem.indexing.watcher"):
            await watcher._backfill_existing([tmp_path])

        assert engine.index_path.await_count == 2
        assert delays == [5.0]
        msgs = [r.message for r in caplog.records if r.name == "memtomem.indexing.watcher"]
        assert any("retryable failure" in m and "attempt 1/3" in m for m in msgs), msgs
        assert any("Startup backfill complete: 3 new chunks indexed" in m for m in msgs), msgs

    async def test_startup_backfill_retries_mid_run_retryable_errors(
        self, tmp_path, monkeypatch, caplog
    ):
        """A mid-run per-file retryable failure (``stats.retryable_errors``,
        #2020) used to be logged at the same level as a permanently broken
        file and forgotten. The root is re-walked — safe because hash-diff
        skips already-upserted chunks — and indexed counts accumulate
        without double-counting."""
        import logging

        delays = self._no_real_sleep(monkeypatch)
        watcher, engine = self._backfill_watcher(
            tmp_path,
            [
                self._backfill_stats(indexed=2, retryable=("a.md: namespace lookup failed",)),
                self._backfill_stats(indexed=1),
            ],
        )

        with caplog.at_level(logging.INFO, logger="memtomem.indexing.watcher"):
            await watcher._backfill_existing([tmp_path])

        assert engine.index_path.await_count == 2
        assert delays == [5.0]
        msgs = [r.message for r in caplog.records if r.name == "memtomem.indexing.watcher"]
        assert any("failed retryably; retrying" in m for m in msgs), msgs
        # The retryable entry gets its retry-status line only — not a second
        # copy inside the generic skipped-or-failed aggregate.
        assert not any("skipped or failed" in m for m in msgs), msgs
        assert any("Startup backfill complete: 3 new chunks indexed" in m for m in msgs), msgs

    async def test_startup_backfill_retry_budget_bounded_and_siblings_unaffected(
        self, tmp_path, monkeypatch, caplog
    ):
        """A root still failing after the last attempt gets the same
        log-and-continue permanent failures always got — bounded budget,
        exponential backoff, and the sibling root still walks."""
        import logging

        d1 = tmp_path / "one"
        d2 = tmp_path / "two"
        d1.mkdir()
        d2.mkdir()
        delays = self._no_real_sleep(monkeypatch)
        failing = self._backfill_stats(retryable=("a.md: namespace lookup failed",))
        watcher, engine = self._backfill_watcher(
            tmp_path, [failing, failing, failing, self._backfill_stats(indexed=1)]
        )

        with caplog.at_level(logging.INFO, logger="memtomem.indexing.watcher"):
            await watcher._backfill_existing([d1, d2])

        assert engine.index_path.await_count == 4
        assert delays == [5.0, 10.0]
        msgs = [r.message for r in caplog.records if r.name == "memtomem.indexing.watcher"]
        assert any("still failing retryably after 3 attempt(s)" in m for m in msgs), msgs
        assert any("Startup backfill complete: 1 new chunks indexed" in m for m in msgs), msgs

    async def test_startup_backfill_mixed_failures_report_permanent_once(
        self, tmp_path, monkeypatch, caplog
    ):
        """A root holding both a retryable file and a permanently broken one
        re-walks for the retryable file — but the broken file's warning (and
        a redaction-blocked path) must be named once, not once per attempt.
        The retry exists for the retryable file; repeating the rest turns a
        single bad file into three identical warnings per restart."""
        import logging

        from memtomem.models import IndexingStats

        self._no_real_sleep(monkeypatch)
        retryable = "a.md: namespace lookup failed"
        permanent = "b.md: binary file detected, skipping"
        stats = IndexingStats(
            total_files=3,
            total_chunks=0,
            indexed_chunks=0,
            skipped_chunks=0,
            deleted_chunks=0,
            duration_ms=0.0,
            errors=(retryable, permanent, "leak.md: redaction_blocked (hits=1)"),
            retryable_errors=(retryable,),
            blocked_files=1,
            blocked_paths=("leak.md",),
        )
        watcher, engine = self._backfill_watcher(tmp_path, [stats, stats, stats])

        with caplog.at_level(logging.INFO, logger="memtomem.indexing.watcher"):
            await watcher._backfill_existing([tmp_path])

        assert engine.index_path.await_count == 3
        msgs = [r.message for r in caplog.records if r.name == "memtomem.indexing.watcher"]
        assert sum("skipped or failed" in m and permanent in m for m in msgs) == 1, msgs
        assert sum("blocked by redaction guard" in m for m in msgs) == 1, msgs
        # The retryable file still gets a status line on every attempt — that
        # one is the point of the retry, so it is not deduped.
        assert sum("failed retryably" in m for m in msgs) == 2, msgs
        assert sum("still failing retryably" in m for m in msgs) == 1, msgs

    async def test_startup_backfill_recovers_transient_namespace_failure(
        self, components, memory_dir, monkeypatch
    ):
        """End-to-end against the real engine: a store that cannot answer the
        namespace preservation lookup on the first walk (issue #2005) and can
        on the second leaves the file *indexed*, not stranded until an
        unrelated filesystem event touches it."""
        from memtomem.errors import NamespaceResolutionError
        from memtomem.indexing.watcher import FileWatcher

        md = memory_dir / "transient.md"
        md.write_text("# transient\n\nindexed only if the retry happens\n", encoding="utf-8")
        components.config.indexing.startup_backfill = True
        self._no_real_sleep(monkeypatch)

        engine = components.index_engine
        real_index_path = engine.index_path
        calls: list[int] = []

        async def flaky_index_path(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise NamespaceResolutionError("namespace lookup failed for transient.md")
            return await real_index_path(*args, **kwargs)

        monkeypatch.setattr(engine, "index_path", flaky_index_path)

        watcher = FileWatcher(
            index_engine=engine,
            config=components.config.indexing,
            debounce_ms=100,
        )
        try:
            await watcher.start()
            assert watcher._backfill_task is not None
            await watcher._backfill_task
        finally:
            await watcher.stop()

        assert len(calls) == 2
        hashes = await components.storage.get_chunk_hashes(md)
        assert len(hashes) > 0, "the retried walk should have indexed the file"

    async def test_startup_backfill_cancel_during_backoff_stops_cleanly(
        self, tmp_path, monkeypatch
    ):
        """``stop()`` cancels the backfill task; a cancel landing inside the
        backoff sleep must abort the root and its siblings rather than being
        swallowed into another attempt (the retry loop re-raises
        ``CancelledError`` around ``index_path``, and ``asyncio.sleep`` is
        itself a cancellation point)."""
        from memtomem.errors import NamespaceResolutionError

        d1 = tmp_path / "one"
        d2 = tmp_path / "two"
        d1.mkdir()
        d2.mkdir()
        sleeping = asyncio.Event()

        async def blocking_sleep(_s: float) -> None:
            sleeping.set()
            await asyncio.Event().wait()  # never completes; only cancellation exits

        monkeypatch.setattr("memtomem.indexing.watcher.asyncio.sleep", blocking_sleep)
        watcher, engine = self._backfill_watcher(
            tmp_path, NamespaceResolutionError("store unavailable")
        )
        task = asyncio.create_task(watcher._backfill_existing([d1, d2]))

        await asyncio.wait_for(sleeping.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # One attempt on the first root, then the cancel — the second root is
        # never walked and no further attempt is made.
        assert engine.index_path.await_count == 1

    async def test_startup_backfill_permanent_failure_not_retried(
        self, tmp_path, monkeypatch, caplog
    ):
        """A non-retryable failure keeps the single-shot log-and-continue —
        retrying a permanently broken root would just triple the noise."""
        import logging

        delays = self._no_real_sleep(monkeypatch)
        watcher, engine = self._backfill_watcher(tmp_path, [ValueError("schema mismatch")])

        with caplog.at_level(logging.ERROR, logger="memtomem.indexing.watcher"):
            await watcher._backfill_existing([tmp_path])

        assert engine.index_path.await_count == 1
        assert delays == []
        msgs = [r.message for r in caplog.records if r.name == "memtomem.indexing.watcher"]
        assert any("Startup backfill failed for" in m for m in msgs), msgs


# ===========================================================================
# 11. memory_dir_stats — per-dir index status for the web widget
# ===========================================================================


class _FakeStorageForStats:
    """Minimal storage stub — only ``get_source_files_with_counts`` is
    exercised by ``memory_dir_stats``. Keeps tests free of embedding
    setup while pinning the aggregation semantics."""

    def __init__(self, rows: list[tuple]) -> None:
        # Shape matches ``SqliteBackend.get_source_files_with_counts``:
        # (path, chunk_count, last_updated, namespaces, avg, min, max)
        self._rows = list(rows)

    async def get_source_files_with_counts(self) -> list[tuple]:
        return list(self._rows)


def _row(path: Path, chunks: int) -> tuple:
    return (path, chunks, "2026-04-19", "default", 100, 50, 200)


class TestMemoryDirStats:
    """``memory_dir_stats`` feeds the web widget's per-dir "(N chunks)" /
    "(not indexed)" badges so users can see which ``memory_dirs`` still
    need a manual reindex."""

    async def test_empty_input_returns_empty(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        storage = _FakeStorageForStats([])
        assert await memory_dir_stats(storage, []) == []

    async def test_missing_dir_reports_exists_false(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        storage = _FakeStorageForStats([])
        nonexistent = tmp_path / "does-not-exist"
        result = await memory_dir_stats(storage, [nonexistent])
        assert len(result) == 1
        entry = result[0]
        assert entry["exists"] is False
        assert entry["chunk_count"] == 0
        assert entry["source_file_count"] == 0

    async def test_empty_dir_has_zero_counts(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [empty_dir])
        assert result[0]["exists"] is True
        assert result[0]["chunk_count"] == 0
        assert result[0]["source_file_count"] == 0
        # ``category`` / ``provider`` are always present so the Web UI
        # never has to guess whether the server supplied them.
        assert result[0]["category"] == "user"
        assert result[0]["provider"] == "user"

    async def test_category_reflects_provider_layout(self, tmp_path):
        """A mix of provider-shaped and user paths produces the right
        ``category`` on each entry — the Web UI consumes this verbatim
        instead of running its own regex."""
        from memtomem.indexing.engine import memory_dir_stats

        user = tmp_path / "notes"
        codex = tmp_path / ".codex" / "memories"
        plans = tmp_path / ".claude" / "plans"
        claude_mem = tmp_path / ".claude" / "projects" / "demo" / "memory"
        for d in (user, codex, plans, claude_mem):
            d.mkdir(parents=True)

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [user, codex, plans, claude_mem])
        by_path = {r["path"]: r["category"] for r in result}
        assert by_path[str(user)] == "user"
        assert by_path[str(codex)] == "codex"
        assert by_path[str(plans)] == "claude-plans"
        assert by_path[str(claude_mem)] == "claude-memory"

    async def test_provider_tags_every_entry(self, tmp_path):
        """Every entry carries ``provider`` tagged per RFC #304 Phase 1:
        ``{user→user, claude-memory→claude, claude-plans→claude,
        codex→openai}``. Client-side vendor grouping consumes this field
        so it must be present on every response row."""
        from memtomem.indexing.engine import memory_dir_stats

        user = tmp_path / "notes"
        codex = tmp_path / ".codex" / "memories"
        plans = tmp_path / ".claude" / "plans"
        claude_mem = tmp_path / ".claude" / "projects" / "demo" / "memory"
        for d in (user, codex, plans, claude_mem):
            d.mkdir(parents=True)

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [user, codex, plans, claude_mem])
        by_path = {r["path"]: r["provider"] for r in result}
        assert by_path[str(user)] == "user"
        assert by_path[str(codex)] == "openai"
        assert by_path[str(plans)] == "claude"
        assert by_path[str(claude_mem)] == "claude"
        # Belt-and-suspenders: no entry should be missing ``provider``.
        assert all("provider" in r for r in result)

    async def test_kind_field_splits_memory_vs_general(self, tmp_path):
        """``kind`` is the single source of truth for the Web UI's
        Memory / General sub-toggle on the Sources page. Provider
        layouts and user-memory folders are ``"memory"``; arbitrary
        user-added RAG folders are ``"general"``. Without this field
        the frontend would have to re-derive the heuristic on its own
        and drift from the server."""
        from memtomem.indexing.engine import memory_dir_stats

        notes = tmp_path / "work" / "docs"
        memories = tmp_path / "memories"
        codex = tmp_path / ".codex" / "memories"
        claude_mem = tmp_path / ".claude" / "projects" / "demo" / "memory"
        for d in (notes, memories, codex, claude_mem):
            d.mkdir(parents=True)

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [notes, memories, codex, claude_mem])
        by_path = {r["path"]: r["kind"] for r in result}
        assert by_path[str(notes)] == "general"
        assert by_path[str(memories)] == "memory"
        assert by_path[str(codex)] == "memory"
        assert by_path[str(claude_mem)] == "memory"
        # Defensive: every row must carry ``kind`` so the Web UI never
        # has to guess.
        assert all("kind" in r for r in result)

    async def test_dir_with_indexed_files_is_aggregated(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        indexed_dir = tmp_path / "indexed"
        indexed_dir.mkdir()
        file_a = indexed_dir / "a.md"
        file_b = indexed_dir / "b.md"
        file_a.write_text("# a")
        file_b.write_text("# b")

        storage = _FakeStorageForStats([_row(file_a, 3), _row(file_b, 5)])
        result = await memory_dir_stats(storage, [indexed_dir])
        assert result[0]["chunk_count"] == 8
        assert result[0]["source_file_count"] == 2

    async def test_per_dir_bucketing(self, tmp_path):
        """Rows under each dir should be attributed only to that dir,
        not leak into sibling entries."""
        from memtomem.indexing.engine import memory_dir_stats

        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        file_in_a = a / "x.md"
        file_in_b = b / "y.md"
        file_in_a.write_text("#")
        file_in_b.write_text("#")

        storage = _FakeStorageForStats([_row(file_in_a, 2), _row(file_in_b, 7)])
        result = await memory_dir_stats(storage, [a, b])
        by_path = {r["path"]: r for r in result}
        assert by_path[str(a)]["chunk_count"] == 2
        assert by_path[str(b)]["chunk_count"] == 7

    async def test_nested_files_count_toward_ancestor_dir(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        parent = tmp_path / "parent"
        nested = parent / "sub" / "deep"
        nested.mkdir(parents=True)
        deep_file = nested / "note.md"
        deep_file.write_text("# deep")

        storage = _FakeStorageForStats([_row(deep_file, 4)])
        result = await memory_dir_stats(storage, [parent])
        assert result[0]["chunk_count"] == 4
        assert result[0]["source_file_count"] == 1

    async def test_preserves_input_order(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        a = tmp_path / "a"
        b = tmp_path / "b"
        c = tmp_path / "c"
        for d in (a, b, c):
            d.mkdir()

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [c, a, b])
        assert [r["path"] for r in result] == [str(c), str(a), str(b)]

    async def test_path_field_is_expanded_form(self, tmp_path, monkeypatch):
        """Response ``path`` is always the expanded form, even when the
        input has a ``~`` prefix.

        Without this, ``~/memories`` came back raw in the response while
        peer endpoints (``/add``, ``/remove``, ``/open``) all returned
        ``str(Path(p).expanduser().resolve())`` — the web UI's per-row
        metadata lookup compared the two and silently dropped badges
        for any tilde-prefixed entry.
        """
        from memtomem.indexing.engine import memory_dir_stats

        set_home(monkeypatch, tmp_path)
        (tmp_path / "memories").mkdir()
        storage = _FakeStorageForStats([])

        result = await memory_dir_stats(storage, ["~/memories"])
        assert result[0]["path"] == str(tmp_path / "memories")
        assert result[0]["path"] != "~/memories"

    async def test_created_at_is_iso_for_existing_dir(self, tmp_path):
        """``created_at`` is the OS filesystem creation time, ISO-8601 UTC.

        Drives the Web UI's "Newest first" / "Oldest first" sort options.
        """
        from memtomem.indexing.engine import memory_dir_stats

        d = tmp_path / "fresh"
        d.mkdir()
        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [d])
        created = result[0]["created_at"]
        assert isinstance(created, str)
        # ISO-8601 with timezone (e.g., "2026-04-29T10:30:00+00:00").
        assert "T" in created and ("+" in created or created.endswith("Z"))

    async def test_created_at_none_when_dir_missing(self, tmp_path):
        """A registered ``memory_dir`` that doesn't exist on disk should
        not crash — it just reports ``created_at=None`` (and the existing
        ``exists=False``)."""
        from memtomem.indexing.engine import memory_dir_stats

        gone = tmp_path / "vanished"
        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [gone])
        assert result[0]["exists"] is False
        assert result[0]["created_at"] is None

    async def test_last_indexed_is_max_updated_at_under_dir(self, tmp_path):
        """``last_indexed`` aggregates ``MAX(updated_at)`` over source
        files under the dir prefix — not just the latest row in the
        whole table."""
        from memtomem.indexing.engine import memory_dir_stats

        d = tmp_path / "active"
        d.mkdir()
        old = d / "old.md"
        new = d / "new.md"
        old.write_text("# old")
        new.write_text("# new")

        # Row shape: (path, chunk_count, last_updated, namespaces, avg, min, max)
        rows = [
            (old, 2, "2026-01-01T00:00:00+00:00", "default", 100, 50, 200),
            (new, 3, "2026-04-29T12:00:00+00:00", "default", 100, 50, 200),
        ]
        storage = _FakeStorageForStats(rows)
        result = await memory_dir_stats(storage, [d])
        assert result[0]["last_indexed"] == "2026-04-29T12:00:00+00:00"

    async def test_last_indexed_none_when_dir_has_no_chunks(self, tmp_path):
        """Empty / un-indexed dirs report ``last_indexed=None`` so the
        Web UI's "Recently indexed" sort can sink them to the bottom."""
        from memtomem.indexing.engine import memory_dir_stats

        d = tmp_path / "empty"
        d.mkdir()
        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [d])
        assert result[0]["chunk_count"] == 0
        assert result[0]["last_indexed"] is None

    async def test_file_count_zero_when_extensions_not_passed(self, tmp_path):
        """Backward compat — fixtures that call the function without
        ``supported_extensions`` get ``file_count=0`` rather than a
        crash, even when the dir has files."""
        from memtomem.indexing.engine import memory_dir_stats

        d = tmp_path / "with-files"
        d.mkdir()
        (d / "a.md").write_text("# a")
        (d / "b.md").write_text("# b")

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [d])
        assert result[0]["file_count"] == 0

    async def test_file_count_walks_disk_when_extensions_passed(self, tmp_path):
        """``file_count`` reflects what's on disk so the Web UI can
        show "{N} files" on un-indexed dirs too — ``source_file_count``
        only counts files with chunks, which is 0 before the user hits
        Reindex."""
        from memtomem.indexing.engine import memory_dir_stats

        d = tmp_path / "fresh"
        d.mkdir()
        (d / "a.md").write_text("# a")
        (d / "sub").mkdir()
        (d / "sub" / "b.md").write_text("# b")
        # Unsupported suffix — should not be counted.
        (d / "ignore.txt").write_text("x")

        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [d], supported_extensions=frozenset({".md"}))
        assert result[0]["file_count"] == 2
        # ``source_file_count`` stays 0 — no chunks indexed yet.
        assert result[0]["source_file_count"] == 0

    async def test_file_count_zero_for_missing_dir(self, tmp_path):
        """A registered dir that doesn't exist on disk returns
        ``file_count=0`` without crashing the gather."""
        from memtomem.indexing.engine import memory_dir_stats

        gone = tmp_path / "vanished"
        storage = _FakeStorageForStats([])
        result = await memory_dir_stats(storage, [gone], supported_extensions=frozenset({".md"}))
        assert result[0]["exists"] is False
        assert result[0]["file_count"] == 0


class TestMemoryDirStatsNestedRoots:
    """Nested configured roots: every number is exclusive (#2524).

    The Sources tree groups each source under its longest-prefix root, and the
    web totals add per-root numbers together. A parent root that also counted
    its nested roots' files showed chunks the tree lists under another group
    and counted them twice in the totals.
    """

    async def test_parent_leaves_out_what_a_nested_root_owns(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        parent = tmp_path / "work"
        child = parent / "notes"
        child.mkdir(parents=True)
        own = parent / "own.md"
        nested = child / "n.md"
        own.write_text("#")
        nested.write_text("#")
        # Distinct timestamps, child newer: with one shared timestamp an
        # inclusive ``last_indexed`` would read the same.
        storage = _FakeStorageForStats(
            [
                (own, 2, "2026-01-01", "default", 1, 1, 1),
                (nested, 7, "2026-06-01", "default", 1, 1, 1),
            ]
        )

        result = await memory_dir_stats(
            storage, [parent, child], supported_extensions=frozenset({".md"})
        )
        by_path = {r["path"]: r for r in result}

        p, c = by_path[str(parent)], by_path[str(child)]
        assert (p["chunk_count"], p["source_file_count"], p["file_count"]) == (2, 1, 1)
        assert p["last_indexed"] == "2026-01-01"
        assert (c["chunk_count"], c["source_file_count"], c["file_count"]) == (7, 1, 1)
        assert c["last_indexed"] == "2026-06-01"

    async def test_order_of_roots_does_not_change_ownership(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        parent = tmp_path / "work"
        child = parent / "notes"
        child.mkdir(parents=True)
        nested = child / "n.md"
        nested.write_text("#")
        storage = _FakeStorageForStats([_row(nested, 7)])

        result = await memory_dir_stats(storage, [child, parent])
        by_path = {r["path"]: r["chunk_count"] for r in result}
        assert by_path == {str(child): 7, str(parent): 0}

    async def test_one_root_listed_twice_reports_the_same_counts(self, tmp_path):
        """A path in two tiers (user and project) is one root, not a tie to 0."""
        from memtomem.indexing.engine import memory_dir_stats

        root = tmp_path / "proj"
        root.mkdir()
        note = root / "a.md"
        note.write_text("#")
        storage = _FakeStorageForStats([_row(note, 3)])

        result = await memory_dir_stats(
            storage, [root, root], supported_extensions=frozenset({".md"})
        )
        assert [(r["chunk_count"], r["file_count"]) for r in result] == [(3, 1), (3, 1)]

    @pytest.mark.skipif(
        sys.platform == "win32", reason="symlink creation needs privileges on Windows"
    )
    async def test_file_symlinked_into_a_nested_root_counts_there(self, tmp_path):
        """Storage keys a symlinked file by its target, so the disk count does too."""
        from memtomem.indexing.engine import memory_dir_stats

        parent = tmp_path / "work"
        child = parent / "notes"
        child.mkdir(parents=True)
        target = child / "n.md"
        target.write_text("#")
        (parent / "alias.md").symlink_to(target)
        storage = _FakeStorageForStats([])

        result = await memory_dir_stats(
            storage, [parent, child], supported_extensions=frozenset({".md"})
        )
        by_path = {r["path"]: r["file_count"] for r in result}
        assert by_path == {str(parent): 0, str(child): 1}

    @pytest.mark.skipif(
        sys.platform == "win32", reason="symlink creation needs privileges on Windows"
    )
    async def test_file_symlinked_into_a_sibling_root_counts_there(self, tmp_path):
        from memtomem.indexing.engine import memory_dir_stats

        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        target = b / "note.md"
        target.write_text("#")
        (a / "alias.md").symlink_to(target)
        storage = _FakeStorageForStats([])

        result = await memory_dir_stats(storage, [a, b], supported_extensions=frozenset({".md"}))
        by_path = {r["path"]: r["file_count"] for r in result}
        assert by_path == {str(a): 0, str(b): 1}


# ===========================================================================
# 11b. norm_dir_prefix — trailing separator pin (#647)
# ===========================================================================


class TestNormDirPrefix:
    """Pin: the trailing separator must come from ``os.sep`` rather than
    a hardcoded ``"/"``.

    Without this pin a regression where someone "tidies" ``os.sep`` back
    to ``"/"`` would still pass on POSIX (because ``os.sep == "/"`` there)
    and only break on the Windows CI leg (#647). Each parameter row
    monkey-patches ``norm_path`` and ``os.sep`` so the test exercises both
    platform shapes from a single Linux/macOS dev box.
    """

    @pytest.mark.parametrize(
        "fake_norm_path,fake_sep,expected",
        [
            # POSIX shape — append "/" if missing.
            ("/foo/bar", "/", "/foo/bar/"),
            # Already-trailing POSIX — no double separator.
            ("/foo/bar/", "/", "/foo/bar/"),
            # Windows shape — append "\\" (this is what os.sep == "\\" buys).
            ("C:\\Users\\foo", "\\", "C:\\Users\\foo\\"),
            # Already-trailing Windows — no double separator.
            ("C:\\Users\\foo\\", "\\", "C:\\Users\\foo\\"),
        ],
    )
    def test_appends_os_sep_not_hardcoded_slash(
        self, monkeypatch, fake_norm_path, fake_sep, expected
    ):
        import os as _os

        from memtomem.indexing import engine

        monkeypatch.setattr("memtomem.storage.sqlite_helpers.norm_path", lambda _p: fake_norm_path)
        monkeypatch.setattr(_os, "sep", fake_sep)
        assert engine.norm_dir_prefix("ignored-by-mock") == expected


# ===========================================================================
# 12. resolve_owning_memory_dir — source → owning dir lookup
# ===========================================================================


class TestResolveOwningMemoryDir:
    """Inverse of :func:`memory_dir_stats`'s bucketing: given a single
    indexed source path, find which configured memory_dir owns it.
    Drives the Web UI's per-source ``memory_dir`` / ``kind`` fields on
    ``GET /api/sources``."""

    def test_source_under_single_dir(self, tmp_path):
        from memtomem.indexing.engine import resolve_owning_memory_dir

        d = tmp_path / "notes"
        d.mkdir()
        f = d / "a.md"
        f.write_text("#")
        owner = resolve_owning_memory_dir(f, [d])
        assert owner == d

    def test_orphan_returns_none(self, tmp_path):
        """A source that isn't under any configured dir is orphan —
        typical after the user removes a dir without purging chunks.
        ``None`` lets the route surface them in the General view rather
        than dropping them silently."""
        from memtomem.indexing.engine import resolve_owning_memory_dir

        d = tmp_path / "registered"
        d.mkdir()
        elsewhere = tmp_path / "unregistered" / "stray.md"
        elsewhere.parent.mkdir()
        elsewhere.write_text("#")
        assert resolve_owning_memory_dir(elsewhere, [d]) is None

    def test_longest_prefix_wins_for_nested_dirs(self, tmp_path):
        """When a parent dir and one of its children are both registered
        (uncommon but legal — e.g. broad RAG corpus + curated subset),
        the deeper match wins so the source is attributed to the more
        specific group the user explicitly opted into."""
        from memtomem.indexing.engine import resolve_owning_memory_dir

        parent = tmp_path / "corpus"
        child = parent / "curated"
        child.mkdir(parents=True)
        f = child / "doc.md"
        f.write_text("#")

        assert resolve_owning_memory_dir(f, [parent, child]) == child
        # Order in the configured list must not change the answer.
        assert resolve_owning_memory_dir(f, [child, parent]) == child

    def test_sibling_with_shared_prefix_does_not_match(self, tmp_path):
        """``/foo`` must not claim files under ``/foo-bar/...`` — the
        trailing-slash normalisation in :func:`norm_dir_prefix` is what
        prevents this. Pin the behaviour."""
        from memtomem.indexing.engine import resolve_owning_memory_dir

        foo = tmp_path / "foo"
        foo_bar = tmp_path / "foo-bar"
        foo.mkdir()
        foo_bar.mkdir()
        sibling_file = foo_bar / "x.md"
        sibling_file.write_text("#")
        assert resolve_owning_memory_dir(sibling_file, [foo]) is None

    def test_tilde_input_is_expanded(self, tmp_path, monkeypatch):
        """The route hands ``config.indexing.memory_dirs`` through
        verbatim (entries may be ``~/...`` form). The helper must
        expand both sides before comparing, otherwise tilde-prefixed
        configured dirs would never match concrete source paths."""
        from memtomem.indexing.engine import resolve_owning_memory_dir

        set_home(monkeypatch, tmp_path)
        (tmp_path / "memories").mkdir()
        f = tmp_path / "memories" / "note.md"
        f.write_text("#")
        owner = resolve_owning_memory_dir(f, ["~/memories"])
        assert owner == (tmp_path / "memories")


class TestMissingVectorReporting:
    """#2115: a run must report the chunks it skipped that carry no vector.

    The production shape is ``mm embedding-reset --mode apply-current``: it
    drops ``chunks_vec`` while the chunk rows and their content hashes
    survive, so the next plain ``mm index`` matches every one of them, reports
    them ``unchanged``, and restores nothing.
    """

    @staticmethod
    def _embedder(dimension: int = 1024) -> AsyncMock:
        embedder = AsyncMock()
        embedder.embed_texts = AsyncMock(
            side_effect=lambda texts, **_: [[0.1] * dimension for _ in texts]
        )
        embedder.dimension = dimension
        embedder.model_name = "stub"
        return embedder

    async def test_a_clean_run_reports_no_gap(self, components, memory_dir):
        (memory_dir / "clean.md").write_text("# Clean\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()

        stats = await components.index_engine.index_path(memory_dir)

        assert stats.indexed_chunks > 0
        assert stats.chunks_missing_vectors == 0

    async def test_a_plain_reindex_after_a_reset_reports_every_skipped_chunk(
        self, components, memory_dir
    ):
        (memory_dir / "reset.md").write_text("# Reset\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        first = await components.index_engine.index_path(memory_dir)
        assert first.indexed_chunks > 0

        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        second = await components.index_engine.index_path(memory_dir)

        # The run looks like a success — that is the whole problem.
        assert second.indexed_chunks == 0
        assert second.skipped_chunks == first.indexed_chunks
        assert second.chunks_missing_vectors == second.skipped_chunks

    async def test_a_forced_reindex_closes_the_gap(self, components, memory_dir):
        (memory_dir / "forced.md").write_text("# Forced\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        await components.index_engine.index_path(memory_dir)
        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        repaired = await components.index_engine.index_path(memory_dir, force=True)

        assert repaired.indexed_chunks > 0
        assert repaired.skipped_chunks == 0
        assert repaired.chunks_missing_vectors == 0

    async def test_a_bm25_only_store_reports_no_gap(self, components, memory_dir):
        """``provider="none"`` has dimension 0: having no vectors is the
        configuration, not a gap, and must not nag on every re-index."""
        (memory_dir / "bm25.md").write_text("# BM25\n\nBody.\n", encoding="utf-8")
        noop = self._embedder(dimension=0)
        noop.model_name = "none"
        components.index_engine._embedder = noop

        await components.index_engine.index_path(memory_dir)
        second = await components.index_engine.index_path(memory_dir)

        assert second.skipped_chunks > 0
        assert second.chunks_missing_vectors == 0

    async def test_an_embedding_failure_is_not_reported_as_a_missing_vector(
        self, components, memory_dir
    ):
        """``skipped`` also counts a file whose embedding raised — those
        chunks were never written, so they are not a vector gap and the
        ``--force`` remedy would not help. Gating on the counter instead of
        the ids would misreport this run.
        """
        (memory_dir / "boom.md").write_text("# Boom\n\nBody.\n", encoding="utf-8")
        failing = self._embedder()
        failing.embed_texts = AsyncMock(side_effect=RuntimeError("provider down"))
        components.index_engine._embedder = failing

        stats = await components.index_engine.index_path(memory_dir)

        assert stats.skipped_chunks > 0
        assert stats.errors
        assert stats.chunks_missing_vectors == 0

    async def test_a_failed_file_still_reports_its_unchanged_vectorless_chunks(
        self, components, memory_dir
    ):
        """A file can hold both an unchanged vector-less chunk and a new one
        whose embedding fails. The failure path returns early, so if it drops
        the unchanged ids the run reports a clean 0 while the store is still
        missing vectors — the exact silence #2115 is about.
        """
        md_path = memory_dir / "mixed.md"
        md_path.write_text("# One\n\nFirst body.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        seeded = await components.index_engine.index_path(memory_dir)
        assert seeded.indexed_chunks > 0

        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        # Append a section so the file carries a new chunk alongside the
        # unchanged one, then make embedding fail for the new chunk.
        md_path.write_text("# One\n\nFirst body.\n\n# Two\n\nSecond body.\n", encoding="utf-8")
        failing = self._embedder()
        failing.embed_texts = AsyncMock(side_effect=RuntimeError("provider down"))
        components.index_engine._embedder = failing

        stats = await components.index_engine.index_path(memory_dir)

        assert stats.errors
        # The pre-existing chunk survived the reset without a vector and is
        # still unretrievable, whatever happened to the new one.
        assert stats.chunks_missing_vectors >= 1

    async def test_a_failed_force_repair_still_reports_the_gap(self, components, memory_dir):
        """The repair itself can fail. ``force`` promotes every unchanged chunk
        into the upsert set, so by the time the embedding raises there is no
        ``unchanged`` list left to read — but those chunks are still in the
        store without vectors, and the operator needs to know the repair did
        not take. Capturing the ids before promotion is what keeps this
        honest; a *successful* force still reports zero, because the count is
        taken from the store afterwards and the vectors are back.
        """
        md_path = memory_dir / "repair.md"
        md_path.write_text("# Repair\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        await components.index_engine.index_path(memory_dir)

        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        failing = self._embedder()
        failing.embed_texts = AsyncMock(side_effect=RuntimeError("provider down"))
        components.index_engine._embedder = failing

        stats = await components.index_engine.index_path(memory_dir, force=True)

        assert stats.errors
        assert stats.chunks_missing_vectors >= 1

    async def test_the_stream_path_reports_the_same_number(self, components, memory_dir):
        (memory_dir / "stream.md").write_text("# Stream\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        await components.index_engine.index_path(memory_dir)
        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        complete = None
        async for event in components.index_engine.index_path_stream(memory_dir):
            if event["type"] == "complete":
                complete = event

        assert complete is not None
        assert complete["skipped_chunks"] > 0
        assert complete["chunks_missing_vectors"] == complete["skipped_chunks"]

    async def test_index_file_reports_its_own_gap(self, components, memory_dir):
        md_path = memory_dir / "single.md"
        md_path.write_text("# Single\n\nBody.\n", encoding="utf-8")
        components.index_engine._embedder = self._embedder()
        await components.index_engine.index_file(md_path)
        await components.storage.reset_embedding_meta(
            dimension=1024, provider="onnx", model="bge-m3"
        )

        stats = await components.index_engine.index_file(md_path)

        assert stats.skipped_chunks > 0
        assert stats.chunks_missing_vectors == stats.skipped_chunks


# ---------------------------------------------------------------------------
# Component-generation lease (#2180)
# ---------------------------------------------------------------------------


class TestGenerationLease:
    """Every entry point that can await ``self._embedder`` must pin the
    generation, or ``revert_to_stored`` closes the embedder mid-run."""

    async def test_index_path_holds_the_generation(self, components, memory_dir):
        """The lease must cover the per-file work, which is where the embed
        calls live — the same window ``_active_runs`` already counts."""
        (memory_dir / "notes.md").write_text("# Keep\n\nContent.")
        engine = components.index_engine
        generation = components.generation
        seen: list[int] = []
        orig = engine._index_file

        async def _watching(fp, force=False, namespace=None, **kwargs):
            seen.append(generation.leases)
            return await orig(fp, force, namespace=namespace, **kwargs)

        engine._index_file = _watching  # type: ignore[method-assign]

        await engine.index_path(memory_dir)

        assert seen and all(count > 0 for count in seen), (
            "a file was indexed without a generation lease held"
        )
        assert generation.leases == 0

    async def test_index_file_holds_the_generation(self, components, memory_dir):
        """The watcher, the CRUD tools, and ``mm index <file>`` all enter
        here rather than through ``index_path``."""
        md_path = memory_dir / "single.md"
        md_path.write_text("# Single\n\nContent.")
        engine = components.index_engine
        generation = components.generation
        seen: list[int] = []
        orig = engine._index_file_locked

        async def _watching(fp, force=False, **kwargs):
            seen.append(generation.leases)
            return await orig(fp, force, **kwargs)

        engine._index_file_locked = _watching  # type: ignore[method-assign]

        await engine.index_file(md_path)

        assert seen == [1]
        assert generation.leases == 0

    async def test_index_path_stream_holds_the_generation_across_yields(
        self, components, memory_dir
    ):
        """A stream run holds one lease for the whole walk, including the
        gaps between files where it is suspended on its consumer."""
        for i in range(2):
            (memory_dir / f"note{i}.md").write_text(f"# Note {i}\n\nBody.")
        engine = components.index_engine
        generation = components.generation

        leases_at_yield: list[int] = []
        async for event in engine.index_path_stream(memory_dir):
            if event["type"] != "complete":
                leases_at_yield.append(generation.leases)

        assert leases_at_yield and all(count > 0 for count in leases_at_yield), (
            "the stream dropped its lease between files"
        )
        assert generation.leases == 0

    async def test_abandoned_stream_releases_the_generation(self, components, memory_dir):
        """A consumer that walks away (client disconnect, HTTPException) must
        not pin the retired generation for the life of the process."""
        for i in range(3):
            (memory_dir / f"note{i}.md").write_text(f"# Note {i}\n\nBody.")
        engine = components.index_engine
        generation = components.generation

        stream = engine.index_path_stream(memory_dir)
        await stream.__anext__()
        assert generation.leases == 1

        await stream.aclose()
        assert generation.leases == 0

    async def test_is_duplicate_holds_the_generation(self, components):
        """A dedup probe is not an indexing run (it stays out of
        ``is_active``) but it still awaits the embedder."""
        engine = components.index_engine
        generation = components.generation
        seen: list[int] = []

        # The probe embeds through the *document* side (``embed_texts``): the
        # text it is asked about is a passage, and an asymmetric model would
        # place a "query: "-prefixed vector away from the stored rows it is
        # compared against.
        async def _watching_embed_texts(texts, **_kwargs):
            seen.append(generation.leases)
            return [[0.0] * engine._embedder.dimension for _ in texts]

        engine._embedder.embed_texts = _watching_embed_texts

        await engine.is_duplicate("some text")

        assert seen == [1]
        assert generation.leases == 0


class TestPartialPersistReadBack:
    """The partial-persist read-back must run on the *writer* connection.

    ``upsert_chunks`` inserts ``OR IGNORE`` against the #691 content-identity
    index, so it can report fewer rows than it was handed. The engine then
    re-reads to find out which chunks actually landed — from *inside* the open
    chunk-write transaction. The read pool's separate WAL connections cannot
    see that transaction, so reading through them reports every genuinely new
    chunk as absent: ``indexed`` collapses to 0, ``new_chunk_ids`` empties, and
    ``_extract_entities_for`` skips the chunks entirely.
    """

    async def test_partial_count_still_reports_the_rows_that_landed(
        self, components, memory_dir, monkeypatch
    ):
        engine = components.index_engine
        storage = components.storage
        fp = memory_dir / "partial.md"
        body = "\n\n".join(
            f"## Section {i}\n\n" + ("partial persist body. " * 40) for i in range(4)
        )
        fp.write_text(f"# P\n\n{body}\n", encoding="utf-8")

        real_upsert = storage.upsert_chunks
        seen: list[int] = []

        async def under_report(chunks, **kwargs):
            written = await real_upsert(chunks, **kwargs)
            seen.append(len(chunks))
            # Simulate a concurrent writer winning the identity race for one
            # chunk: everything else really is on disk under this transaction.
            return max(written - 1, 1)

        monkeypatch.setattr(storage, "upsert_chunks", under_report)

        result = await engine._index_file(fp, force=False)

        # The partial-count branch is the one under test; a single-chunk file
        # would take the equal-count fast path and never read back.
        assert seen and seen[0] > 1
        assert result["indexed"] == seen[0] - 1 or result["indexed"] == seen[0]
        assert result["indexed"] > 0
        assert result["new_chunk_ids"]
        assert result["mutated"] is True


class TestDefaultChunkerRegistry:
    """#2622 — an engine built without a registry chunks like the server does.

    ``IndexEngine(registry=None)`` is what revert-to-stored rebuilds and what
    ``mm memory doctor`` constructs. Without a hard chunk budget its own
    chunker list dropped the code chunkers and built ``MarkdownChunker``
    without the configured sizes, so those paths skipped code files the server
    indexes and chunked Markdown differently.
    """

    # Two paragraphs per section, so the Markdown chunker emits more than one
    # chunk per section and a configured overlap has somewhere to show.
    _SAMPLE = "".join(
        f"# {title}\n\n"
        + " ".join(f"{title}{i} lorem ipsum dolor sit amet consectetur" for i in range(40))
        + "\n\n"
        + " ".join(f"{title}b{i} lorem ipsum dolor sit amet consectetur" for i in range(40))
        + "\n\n"
        for title in ("alpha", "beta")
    )

    @staticmethod
    def _sized_config():
        from memtomem.config import Mem2MemConfig

        config = Mem2MemConfig()
        # Non-default values, set before anything copies them: MarkdownChunker
        # reads the config once, in its constructor.
        config.indexing.min_chunk_tokens = 16
        config.indexing.chunk_overlap_tokens = 32
        return config

    @staticmethod
    def _shape(chunks: list[Chunk]) -> list[tuple]:
        # Content and the retrieval metadata; ids and timestamps are generated.
        return [(c.content, c.metadata.heading_hierarchy, c.metadata.chunk_type) for c in chunks]

    def test_engine_without_registry_registers_the_code_chunkers(self) -> None:
        from memtomem.config import Mem2MemConfig

        config = Mem2MemConfig().indexing
        assert not config.hard_max_chunk_tokens, "premise: the default has no hard budget"
        engine = IndexEngine(storage=None, embedder=None, config=config)  # type: ignore[arg-type]
        supported = engine._registry.supported_extensions()
        assert {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs"} <= supported, supported
        # Every default discovery extension has a chunker, so a scan selects all of them.
        assert config.supported_extensions <= supported, config.supported_extensions - supported

    def test_an_explicit_registry_is_kept(self) -> None:
        from memtomem.chunking.registry import ChunkerRegistry
        from memtomem.config import Mem2MemConfig

        registry = ChunkerRegistry([])
        engine = IndexEngine(
            storage=None,  # type: ignore[arg-type]
            embedder=None,  # type: ignore[arg-type]
            config=Mem2MemConfig().indexing,
            registry=registry,
        )
        assert engine._registry is registry

    def test_engine_without_registry_applies_the_configured_markdown_sizes(self) -> None:
        # An expectation independent of any other registry: both sides of the
        # parity test below come from one builder, so a builder that dropped
        # the config would keep them equal while both ignored it.
        config = self._sized_config()
        engine = IndexEngine(storage=None, embedder=None, config=config.indexing)  # type: ignore[arg-type]
        chunks = engine._registry.chunk_file(Path("sample.md"), self._SAMPLE)
        assert len(chunks) == 4, [len(c.content) for c in chunks]
        first, second = chunks[0].content, chunks[1].content
        shared = max(
            (k for k in range(1, min(len(first), len(second))) if first.endswith(second[:k])),
            default=0,
        )
        # 32 overlap tokens carry a tail of the first chunk into the second; the
        # unconfigured chunker carries none.
        assert shared >= 64, (shared, second[:80])

    @pytest.mark.asyncio
    async def test_engine_without_registry_matches_the_startup_components(
        self, tmp_path, monkeypatch
    ) -> None:
        from memtomem.server.component_factory import close_components, create_components

        from .helpers import isolate_memtomem_env

        isolate_memtomem_env(monkeypatch)
        config = self._sized_config()
        config.storage.sqlite_path = tmp_path / "parity.db"
        config.indexing.memory_dirs = [tmp_path]
        config.embedding.dimension = 1024
        config.search.enable_dense = False
        comp = await create_components(config)
        try:
            startup = comp.index_engine._registry
            fallback = IndexEngine(
                storage=None,  # type: ignore[arg-type]
                embedder=None,  # type: ignore[arg-type]
                config=config.indexing,
            )._registry
            assert startup.supported_extensions() == fallback.supported_extensions()
            path = Path("sample.md")
            assert self._shape(startup.chunk_file(path, self._SAMPLE)) == self._shape(
                fallback.chunk_file(path, self._SAMPLE)
            )
        finally:
            await close_components(comp)


class TestBulkWorkerPool:
    """#2744: bulk ``index_path`` used to create one task per discovered file
    and let them all queue on the file-pipeline slot, so a 50,000-file root
    held 50,000 live task objects for eight running bodies. A fixed set of
    ``_FILE_CONCURRENCY`` workers now pulls files off a shared cursor; the
    per-file outcome still lands in its file's positional slot.
    """

    @staticmethod
    def _ok(i: int) -> dict:
        return {"total": 1, "indexed": 1, "skipped": 0, "deleted": 0, "errors": []}

    @staticmethod
    async def _settled(run: asyncio.Task, ready, *, timeout: float = 5.0) -> None:
        """Spin until ``ready()`` holds; fail if the run ends first or the clock runs out."""
        async with asyncio.timeout(timeout):
            while not ready():
                if run.done():
                    run.result()  # raise the run's own error if it has one
                    pytest.fail("the run finished before the workers were parked")
                await asyncio.sleep(0)

    @staticmethod
    async def _reap(run: asyncio.Task) -> None:
        if not run.done():
            run.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run

    @staticmethod
    def _stub_bulk(engine, monkeypatch, files, locked):
        """Drive ``_index_path_inner``'s orchestration with the file worker replaced."""
        monkeypatch.setattr(engine, "discover_indexable_files", lambda *a, **k: list(files))
        monkeypatch.setattr(
            engine,
            "_resolve_namespaces_per_file",
            AsyncMock(return_value=["default"] * len(files)),
        )
        monkeypatch.setattr(engine, "_index_file_locked", locked)

    async def test_live_file_tasks_stay_bounded_by_the_worker_count(
        self, components, memory_dir, monkeypatch
    ):
        """1,000 discovered files, eight workers parked: the run adds at most
        the workers plus itself to the loop, not one task per file."""
        engine = components.index_engine
        files = [memory_dir / f"f{i}.md" for i in range(1000)]
        gate = asyncio.Event()
        entered = 0

        async def locked(fp, force, **kwargs):
            nonlocal entered
            entered += 1
            await gate.wait()
            return self._ok(0), 0.0

        self._stub_bulk(engine, monkeypatch, files, locked)
        baseline = len(asyncio.all_tasks())
        run = asyncio.create_task(engine.index_path(memory_dir, recursive=True))
        try:
            await self._settled(run, lambda: entered >= _FILE_CONCURRENCY)
            live = len(asyncio.all_tasks()) - baseline
            assert live <= _FILE_CONCURRENCY + 1, (
                f"{live} live tasks for {_FILE_CONCURRENCY} workers and 1,000 files"
            )
            gate.set()
            stats = await run
        finally:
            await self._reap(run)
        assert stats.total_files == 1000
        assert entered == 1000

    async def test_outcomes_land_in_their_files_slots_whatever_the_finish_order(
        self, components, memory_dir, monkeypatch
    ):
        """Twelve files finishing in reverse order within each worker wave,
        with success, retryable, blocked and permanent outcomes interleaved:
        every error names its own file, the retryable and blocked lists keep
        file order, and new chunk ids follow file order, not finish order."""
        engine = components.index_engine
        n = 12
        files = [memory_dir / f"f{i}.md" for i in range(n)]
        ids = {i: uuid4() for i in range(0, n, 4)}
        release = [asyncio.Event() for _ in range(n)]
        entered: list[int] = []

        async def locked(fp, force, **kwargs):
            i = files.index(fp)
            entered.append(i)
            await release[i].wait()
            if i % 4 == 1:
                raise RetryableError("retry me")
            if i % 4 == 2:
                raise PrivacyRejection(path=fp, hit_count=1, scope="user", decision="blocked")
            if i % 4 == 3:
                raise ValueError("boom")
            result = self._ok(i)
            result["new_chunk_ids"] = [ids[i]]
            result["resolved_namespace"] = f"ns{i}"
            return result, 0.0

        self._stub_bulk(engine, monkeypatch, files, locked)
        run = asyncio.create_task(engine.index_path(memory_dir, recursive=True))
        try:
            # Wave 1: the eight workers take files 0..7; let them finish 7 → 0.
            await self._settled(run, lambda: len(entered) >= _FILE_CONCURRENCY)
            assert sorted(entered) == list(range(_FILE_CONCURRENCY))
            for i in reversed(range(_FILE_CONCURRENCY)):
                release[i].set()
            # Wave 2: the remaining four, again finishing in reverse.
            await self._settled(run, lambda: len(entered) >= n)
            for i in reversed(range(_FILE_CONCURRENCY, n)):
                release[i].set()
            stats = await run
        finally:
            await self._reap(run)

        assert stats.total_files == n
        assert stats.indexed_chunks == 3
        assert stats.new_chunk_ids == (ids[0], ids[4], ids[8])
        assert stats.applied_namespaces == ("ns0", "ns4", "ns8")
        assert stats.retryable_errors == tuple(f"f{i}.md: retry me" for i in (1, 5, 9))
        assert stats.blocked_paths == tuple(str(files[i]) for i in (2, 6, 10))
        assert stats.blocked_files == 3
        for i in (3, 7, 11):
            assert f"f{i}.md: boom" in stats.errors
        for i in (2, 6, 10):
            assert (
                f"f{i}.md: redaction_blocked (hits=1, scope=user, decision=blocked)" in stats.errors
            )

    async def test_cancelling_the_run_reaps_the_workers(self, components, memory_dir, monkeypatch):
        """Cancel while every worker is parked (as on a contended sidecar): the
        run raises ``CancelledError``, no worker task survives it, and the
        engine's active-run count returns to zero."""
        engine = components.index_engine
        files = [memory_dir / f"f{i}.md" for i in range(40)]
        gate = asyncio.Event()
        entered = 0

        async def locked(fp, force, **kwargs):
            nonlocal entered
            entered += 1
            await gate.wait()
            return self._ok(0), 0.0

        self._stub_bulk(engine, monkeypatch, files, locked)
        baseline = len(asyncio.all_tasks())
        run = asyncio.create_task(engine.index_path(memory_dir, recursive=True))
        try:
            await self._settled(run, lambda: entered >= _FILE_CONCURRENCY)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        finally:
            await self._reap(run)
        await asyncio.sleep(0)
        assert len(asyncio.all_tasks()) == baseline
        assert engine._active_runs == 0
        assert entered == _FILE_CONCURRENCY

    async def test_a_cancelled_files_worker_stops_and_the_others_finish_the_run(
        self, components, memory_dir, monkeypatch
    ):
        """A ``CancelledError`` raised inside one file's pipeline while the run
        itself goes on (no shipped pipeline does this; ``gather`` kept it as a
        silent result) stops that worker. The other workers drain the cursor,
        so every other file is still attempted, and the file is named in
        ``errors`` instead of being omitted."""
        engine = components.index_engine
        n = 12
        files = [memory_dir / f"f{i}.md" for i in range(n)]
        attempted: list[str] = []

        async def locked(fp, force, **kwargs):
            attempted.append(fp.name)
            await asyncio.sleep(0)
            if fp.name == "f3.md":
                raise asyncio.CancelledError()
            return self._ok(0), 0.0

        self._stub_bulk(engine, monkeypatch, files, locked)
        stats = await asyncio.wait_for(engine.index_path(memory_dir, recursive=True), 5.0)
        assert sorted(attempted) == sorted(f.name for f in files)
        assert stats.total_files == n
        assert stats.indexed_chunks == n - 1
        assert stats.errors == ("f3.md: cancelled",)
        assert stats.retryable_errors == ()

    async def test_files_no_worker_reached_are_reported_not_dropped(
        self, components, memory_dir, monkeypatch
    ):
        """With one worker, a cancelled file leaves nobody to reach the files
        behind it. They must show up in ``errors`` rather than disappear
        behind a ``total_files`` that still counts them."""
        engine = components.index_engine
        monkeypatch.setattr(engine_mod, "_FILE_CONCURRENCY", 1)
        files = [memory_dir / f"f{i}.md" for i in range(4)]
        attempted: list[str] = []

        async def locked(fp, force, **kwargs):
            attempted.append(fp.name)
            if fp.name == "f0.md":
                raise asyncio.CancelledError()
            return self._ok(0), 0.0

        self._stub_bulk(engine, monkeypatch, files, locked)
        stats = await asyncio.wait_for(engine.index_path(memory_dir, recursive=True), 5.0)
        assert attempted == ["f0.md"]
        assert stats.total_files == 4
        assert stats.indexed_chunks == 0
        assert stats.errors == (
            "f0.md: cancelled",
            "f1.md: not attempted",
            "f2.md: not attempted",
            "f3.md: not attempted",
        )
        assert stats.retryable_errors == ()
