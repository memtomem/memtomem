"""Tests for ``mm status`` — terminal mirror of the MCP ``mem_status`` tool (#382)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import click
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.cli.status_cmd import _style_status_lines
from memtomem.config import Mem2MemConfig
from memtomem.errors import (
    SchemaDowngradeError,
    SchemaMigrationBlockedError,
    StorageStartupError,
)
from memtomem.indexing.watcher import effective_watcher_backend
from memtomem.runtime.project_context import _resolve_project_context_from_dirs
from memtomem.server.tools.status_config import (
    StatusLine,
    _shorten_status_path,
    _status_source_lines,
    _status_source_matches_project_root,
    _status_source_project_root,
    collect_status_report,
    iter_status_lines,
    render_status_report,
)


def _mock_components(
    *,
    total_chunks: int = 0,
    total_sources: int = 0,
    source_files: list[Path] | None = None,
    stored_embedding_info: dict | None = None,
    embedding_mismatch: dict | None = None,
    dense_coverage: dict | None = None,
    vector_count: int | None = None,
    config: Mem2MemConfig | None = None,
) -> SimpleNamespace:
    """Build a minimal ``Components``-shaped mock for ``mm status`` tests.

    ``AppContext.from_components`` reads ``config``, ``storage``, and
    ``embedder`` off the container; ``format_status_report`` reads
    ``app.storage.get_stats()`` / ``get_all_source_files()`` plus the two
    optional ``stored_embedding_info`` / ``embedding_mismatch`` attributes.
    A ``SimpleNamespace`` covers all of that without dragging in the real
    ``Components`` dataclass (which would require building a SqliteBackend
    and an embedder).

    ``dense_coverage`` opts in to a stubbed ``get_dense_coverage`` so the
    report's coverage line is exercised. Leaving it ``None`` keeps the
    attribute off the namespace — ``hasattr`` returns False and the
    formatter skips the line, matching older storage doubles.
    ``vector_count`` does the same for ``get_vector_count``.
    """
    config = config or Mem2MemConfig()
    storage = SimpleNamespace(
        get_stats=AsyncMock(
            return_value={"total_chunks": total_chunks, "total_sources": total_sources}
        ),
        get_all_source_files=AsyncMock(return_value=list(source_files or [])),
        stored_embedding_info=stored_embedding_info,
        embedding_mismatch=embedding_mismatch,
        # The status report compares this with ``search.tokenizer`` (#3936).
        fts_tokenizer=config.search.tokenizer,
        fts_tokenizer_effective=config.search.tokenizer,
    )
    if dense_coverage is not None:
        storage.get_dense_coverage = AsyncMock(return_value=dense_coverage)
    if vector_count is not None:
        storage.get_vector_count = AsyncMock(return_value=vector_count)
    return SimpleNamespace(
        config=config,
        storage=storage,
        embedder=SimpleNamespace(),
    )


def _patched_cli_components(comp: SimpleNamespace):
    @asynccontextmanager
    async def fake():
        yield comp

    return fake


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


class TestStatusRegistration:
    """``mm status`` is wired into the top-level CLI group."""

    def test_status_in_top_level_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "status" in result.output

    async def test_fusion_settings_match_human_and_structured_status(self):
        from memtomem.server.context import AppContext

        search = {
            "rrf_k": 100,
            "rrf_weights": [0.5, 0.5],
            "bm25_candidates": 20,
            "dense_candidates": 80,
        }
        comp = _mock_components(config=Mem2MemConfig(search=search))
        data = await collect_status_report(AppContext.from_components(comp))
        assert {key: data["config"][key] for key in search} == search
        text = render_status_report(data)
        assert "RRF k:     100" in text
        assert "RRF weights: [0.5, 0.5]" in text
        assert "BM25 candidates: 20" in text
        assert "Dense candidates: 80" in text

    def test_status_help_describes_command(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["status", "--help"])
        assert result.exit_code == 0
        assert "indexing statistics" in result.output
        # Cross-reference to mem_status so users learn the symmetry.
        assert "mem_status" in result.output


class TestStatusOutput:
    """Happy-path rendering matches the MCP ``mem_status`` text shape."""

    def test_basic_output_renders_all_sections(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=42, total_sources=7)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output

        # Header + stats sections must appear so users recognize the same
        # report they get from ``mem_status``.
        assert "memtomem Status" in result.output
        assert "Index stats" in result.output
        assert "Total chunks:  42" in result.output
        assert "Source files:  7" in result.output
        assert "Immutable fields (set once at init)" in result.output

    def test_orphan_count_appended_when_files_missing(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 3 indexed sources, only 1 present on disk → 2 orphaned.
        present = tmp_path / "present.md"
        present.write_text("hi")
        missing_a = tmp_path / "missing_a.md"
        missing_b = tmp_path / "missing_b.md"
        comp = _mock_components(
            total_chunks=3,
            total_sources=3,
            source_files=[present, missing_a, missing_b],
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "2 orphaned" in result.output
        assert "mm gc orphan-sources" in result.output

    def test_dense_coverage_line_emitted_full(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            total_chunks=42,
            total_sources=7,
            dense_coverage={"total": 42, "with_dense": 42},
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "Dense vectors: 42/42 (100.0%)" in result.output
        # Full coverage is the happy path — no hint suffix should appear.
        assert "BM25-only" not in result.output
        assert "partial dense coverage" not in result.output

    def test_dense_coverage_line_flags_bm25_only(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The motivating failure: chunks indexed without an embedding
        # row, so dense retrieval returns nothing while BM25 still
        # works. The hint must be loud enough that users connect the
        # dots without reading code.
        comp = _mock_components(
            total_chunks=42,
            total_sources=7,
            dense_coverage={"total": 42, "with_dense": 0},
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "Dense vectors: 0/42 (0.0%)" in result.output
        assert "BM25-only" in result.output
        assert "dense retrieval will return nothing" in result.output

    def test_dense_coverage_line_flags_partial(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            total_chunks=42,
            total_sources=7,
            dense_coverage={"total": 42, "with_dense": 21},
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "Dense vectors: 21/42 (50.0%)" in result.output
        assert "partial dense coverage" in result.output

    def test_dense_coverage_line_skipped_when_method_missing(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No ``dense_coverage=`` → helper omits the method on the
        # storage namespace → formatter skips the line entirely.
        comp = _mock_components(total_chunks=42, total_sources=7)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "Dense vectors:" not in result.output

    def test_colored_output_preserves_plain_text(self) -> None:
        # Styling and plain rendering consume the same StatusLine parts,
        # so unstyle(styled) must reproduce render_status_report exactly.
        import asyncio

        from memtomem.server.context import AppContext

        comp = _mock_components(
            total_chunks=53,
            total_sources=25,
            stored_embedding_info={"provider": "onnx", "model": "bge-m3", "dimension": 1024},
            dense_coverage={"total": 53, "with_dense": 53},
        )
        data = asyncio.run(collect_status_report(AppContext.from_components(comp)))

        styled = _style_status_lines(iter_status_lines(data))

        assert click.unstyle(styled) == render_status_report(data)
        assert "\x1b[" in styled
        assert "\x1b[36m" in styled  # cyan title/path/commands
        assert "\x1b[32m" in styled  # full dense coverage
        assert "\x1b[33m" in styled  # immutable guidance

    @pytest.mark.parametrize(
        ("with_dense", "total", "percent", "state", "hint", "ansi_color"),
        [
            (42, 42, 100.0, "full", "", "\x1b[32m"),
            (
                21,
                42,
                50.0,
                "partial",
                "  (partial dense coverage — some chunks BM25-only)",
                "\x1b[33m",
            ),
            (
                0,
                42,
                0.0,
                "none",
                "  (BM25-only — dense retrieval will return nothing)",
                "\x1b[31m",
            ),
            (0, 0, None, "empty", "", "\x1b[33m"),
        ],
    )
    def test_dense_coverage_color_thresholds(
        self,
        with_dense: int,
        total: int,
        percent: float | None,
        state: str,
        hint: str,
        ansi_color: str,
    ) -> None:
        line = StatusLine(
            "dense",
            key="Dense vectors: ",
            value=f"{with_dense}/{total}",
            suffix=f" ({percent}%){hint}" if percent is not None else "",
            meta={"state": state},
        )

        styled = _style_status_lines([line])

        assert click.unstyle(styled) == line.text
        assert ansi_color in styled

    def test_no_color_disables_status_styling(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setenv("NO_COLOR", "1")

        # color=True forces click to keep ANSI codes in the captured
        # output, so their absence proves NO_COLOR won, not the non-tty
        # stripping CliRunner does by default.
        result = runner.invoke(cli, ["status"], color=True)

        assert result.exit_code == 0, result.output
        assert "\x1b[" not in result.output

    def test_embedding_mismatch_warning_block_emitted(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            embedding_mismatch={
                "stored": {"provider": "ollama", "model": "bge-m3", "dimension": 1024},
                "configured": {"provider": "ollama", "model": "nomic", "dimension": 768},
            },
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        # Pin the full ``Warnings`` block schema, not just `kind` / `fix` —
        # the ``mem_status`` docstring advertises ``stored`` / ``configured``
        # / ``doc`` as stable keys monitoring probes pattern-match on, so
        # silent renames or dropped fields would break uptime dashboards
        # without any test catching it.
        assert "Warnings" in result.output
        assert "kind:       embedding_dim_mismatch" in result.output
        assert "stored:     ollama/bge-m3 (1024d)" in result.output
        assert "configured: ollama/nomic (768d)" in result.output
        assert "fix:        uv run mm embedding-reset --mode apply-current" in result.output
        assert "doc:        docs/guides/configuration.md#reset-flow" in result.output


class TestStatusSourceRendering:
    """Source roots stay useful when provider discovery registers many dirs."""

    def test_empty_source_tier_renders_count_and_none(self) -> None:
        lines = _status_source_lines("Project sources", [], group_providers=False)

        assert [line.text for line in lines] == ["Project sources: 0 (none)"]

    def test_single_source_uses_indented_short_home_path(self) -> None:
        source = Path.home() / ".memtomem" / "memories"
        lines = _status_source_lines("User sources", [str(source)], group_providers=True)

        assert [line.text for line in lines] == [
            "User sources:    1",
            f"  - {Path('~') / '.memtomem' / 'memories'}",
        ]

    def test_repeated_provider_dirs_are_grouped_in_first_seen_order(self) -> None:
        home = Path.home()
        sources = [
            str(home / ".memtomem" / "memories"),
            str(home / ".claude" / "plans"),
            *(str(home / ".claude" / "projects" / f"project-{i}" / "memory") for i in range(55)),
            str(home / ".codex" / "memories"),
        ]

        lines = _status_source_lines("User sources", sources, group_providers=True)

        assert [line.text for line in lines] == [
            "User sources:    58",
            f"  - {Path('~') / '.memtomem' / 'memories'}",
            f"  - {Path('~') / '.claude' / 'plans'}",
            "  - Claude project memories (55 dirs)",
            f"  - {Path('~') / '.codex' / 'memories'}",
            "  … (use `mm status --json` for full paths)",
        ]

    def test_exact_cap_has_no_hint_and_cap_plus_one_reports_remainder(self) -> None:
        exact = [f"/opt/memtomem/source-{i}" for i in range(8)]
        capped = _status_source_lines("Project sources", exact, group_providers=False)
        overflow = _status_source_lines(
            "Project sources", [*exact, "/opt/memtomem/source-8"], group_providers=False
        )

        assert len(capped) == 9  # header + eight paths
        assert all("…" not in line.text for line in capped)
        assert [line.text for line in overflow[1:9]] == [f"  - {path}" for path in exact]
        assert overflow[-1].text == "  … (+1 more; use `mm status --json`)"

    def test_remainder_counts_dirs_represented_by_hidden_group(self) -> None:
        paths = [f"/opt/memtomem/custom-{i}" for i in range(8)]
        paths.extend(rf"C:\Users\alice\.claude\projects\project-{i}\memory" for i in range(3))

        lines = _status_source_lines("User sources", paths, group_providers=True)

        assert lines[-1].text == "  … (+3 more; use `mm status --json`)"

    def test_first_user_source_stays_explicit_when_provider_dirs_repeat(self) -> None:
        """``memory_dirs[0]`` is the write destination and must not fold into a group (#3531)."""
        home = Path.home()
        write_dest = str(home / ".claude" / "projects" / "primary" / "memory")
        sources = [
            write_dest,
            str(home / ".claude" / "projects" / "other-a" / "memory"),
            str(home / ".claude" / "projects" / "other-b" / "memory"),
        ]

        lines = _status_source_lines(
            "User sources",
            sources,
            group_providers=True,
            keep_first=True,
        )

        assert [line.text for line in lines] == [
            "User sources:    3",
            f"  - {Path('~') / '.claude' / 'projects' / 'primary' / 'memory'}",
            "  - Claude project memories (2 dirs)",
            "  … (use `mm status --json` for full paths)",
        ]

    def test_current_project_source_is_prioritized_before_cap(self) -> None:
        current_root = "/work/current"
        current_source = f"{current_root}/.memtomem/memories.local"
        project_sources = [
            *(f"/work/project-{i}/.memtomem/memories.local" for i in range(8)),
            current_source,
        ]
        data = {
            "config": {
                "storage_backend": "sqlite",
                "db_path": "/opt/mm/memtomem.db",
                "embedding": {"provider": "none", "model": None, "dimension": 0},
                "top_k": 10,
                "rrf_k": 60,
                "watcher_backend": "native",
                "memory_dirs": [],
                "project_memory_dirs": project_sources,
            },
            "runtime": {"cwd": current_root, "project_context_root": current_root},
            "index": {
                "total_chunks": 0,
                "total_sources": 0,
                "orphaned_sources": 0,
                "dense_coverage": None,
            },
            "immutable": {},
            "warnings": [],
        }

        rendered = [line.text for line in iter_status_lines(data)]
        project_header = rendered.index("Project sources: 9")

        assert rendered[project_header + 1] == f"  - {current_source}"
        assert rendered[project_header + 9] == "  … (+1 more; use `mm status --json`)"

    def test_nested_project_sources_do_not_hide_current_root_source(self) -> None:
        current_root = "/work/current"
        current_source = f"{current_root}/.memtomem/memories.local"
        nested_sources = [f"{current_root}/nested-{i}/.memtomem/memories.local" for i in range(8)]

        lines = _status_source_lines(
            "Project sources",
            [*nested_sources, current_source],
            group_providers=False,
            priority_root=current_root,
        )

        assert lines[1].text == f"  - {current_source}"
        assert [line.text for line in lines[2:9]] == [
            f"  - {source}" for source in nested_sources[:7]
        ]
        assert lines[-1].text == "  … (+1 more; use `mm status --json`)"

    def test_windows_current_project_match_is_case_insensitive(self) -> None:
        current_source = r"C:\Users\Alice\project\.memtomem\memories.local"
        sources = [
            *(rf"D:\work\project-{i}\.memtomem\memories.local" for i in range(8)),
            current_source,
        ]

        lines = _status_source_lines(
            "Project sources",
            sources,
            group_providers=False,
            priority_root=r"c:\users\alice\project",
        )

        assert lines[1].text == f"  - {current_source}"
        assert lines[-1].text == "  … (+1 more; use `mm status --json`)"

    def test_priority_match_follows_the_project_context_resolver(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The hoist rule must not be stricter than the rule that names the root.

        ``_resolve_project_context_from_dirs`` accepts any leaf under
        ``.memtomem``, so ``config.d`` entries and hand-edited ``config.json``
        files can produce a ``Project root:`` line.  A leaf whitelist here
        would print that root and then truncate its own source away.

        This pins the *structural* half only — both sides read a resolved
        absolute path here, which is the shape ``collect_status_report``
        feeds.  The normalization that makes that true for a registration
        written as ``~/...`` or a relative string is a separate axis, pinned
        by ``test_unresolved_registration_stays_hoisted_end_to_end``.
        """
        project_root = tmp_path / "current"
        source = project_root / ".memtomem" / "notes"
        source.mkdir(parents=True)
        monkeypatch.chdir(project_root)

        resolved = _resolve_project_context_from_dirs([str(source)])

        assert resolved == project_root.resolve()
        assert _status_source_matches_project_root(str(source.resolve()), str(resolved))

    @staticmethod
    def _collect_with_project_dirs(registrations: list[str]) -> dict:
        """Run the real collector over *registrations* and return its report."""
        import asyncio

        from memtomem.server.context import AppContext

        comp = _mock_components(
            config=Mem2MemConfig(indexing={"project_memory_dirs": registrations}),
        )
        return asyncio.run(collect_status_report(AppContext.from_components(comp)))

    @staticmethod
    def _eight_other_project_dirs(tmp_path: Path) -> list[str]:
        others = []
        for index in range(8):
            other = tmp_path / f"other-{index}" / ".memtomem" / "memories.local"
            other.mkdir(parents=True)
            others.append(str(other))
        return others

    @pytest.mark.parametrize("shape", ["relative", "tilde"])
    def test_unresolved_registration_stays_hoisted_end_to_end(
        self, shape: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The resolver resolves; the matcher compares strings — pin the bridge.

        ``_resolve_project_context_from_dirs`` calls ``expanduser().resolve()``
        on every registered dir, while ``_status_source_matches_project_root``
        does a plain string comparison.  ``collect_status_report`` is the only
        thing that makes the two agree, so a registration written as a relative
        or ``~``-shaped string stays hoisted only while it publishes
        ``project_memory_dirs`` in the same normalized form.  Both shapes are
        exercised because ``expanduser()`` and ``resolve()`` each cover only
        one of them.
        """
        project_root = tmp_path / "active-project"
        active = project_root / ".memtomem" / "notes"
        active.mkdir(parents=True)
        others = self._eight_other_project_dirs(tmp_path)
        monkeypatch.chdir(project_root)

        if shape == "relative":
            registration = ".memtomem/notes"
        else:
            monkeypatch.setenv("HOME", str(tmp_path))
            monkeypatch.setenv("USERPROFILE", str(tmp_path))
            registration = "~/active-project/.memtomem/notes"

        data = self._collect_with_project_dirs([*others, registration])

        # Asserted against the path built in this test, not against the
        # renderer's own helper: the published entry must already be the
        # resolved absolute path, or the string matcher has nothing to match.
        assert data["config"]["project_memory_dirs"][-1] == str(active.resolve())

        rendered = [line.text for line in iter_status_lines(data)]
        header = rendered.index("Project sources: 9")
        assert "active-project" in rendered[header + 1]
        assert rendered[header + 9] == "  … (+1 more; use `mm status --json`)"

    def test_symlinked_registration_is_canonicalized_before_matching(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Canonicalization, not mere absolutization, is what the matcher needs.

        The resolver compares a *resolved* cwd against a *resolved* registered
        root, so an alias registration only lines up after ``resolve()``.
        Swapping the collector to ``absolute()`` would publish the alias path
        and silently drop the hoist — a shape the relative and ``~`` cases
        above cannot tell apart.
        """
        real_root = tmp_path / "active-project"
        active = real_root / ".memtomem" / "notes"
        active.mkdir(parents=True)
        alias = tmp_path / "alias"
        try:
            alias.symlink_to(real_root, target_is_directory=True)
        except (OSError, NotImplementedError):  # pragma: no cover - platform dependent
            pytest.skip("symlink creation is not permitted here")
        others = self._eight_other_project_dirs(tmp_path)
        monkeypatch.chdir(real_root)

        data = self._collect_with_project_dirs([*others, str(alias / ".memtomem" / "notes")])

        assert data["config"]["project_memory_dirs"][-1] == str(active.resolve())

        rendered = [line.text for line in iter_status_lines(data)]
        header = rendered.index("Project sources: 9")
        assert "active-project" in rendered[header + 1]

    def test_posix_colon_root_is_not_treated_as_a_windows_drive(self) -> None:
        """``:`` is legal in a POSIX path — only a leading ASCII letter is a drive.

        Classifying such a root as Windows-shaped would case-fold it and fold
        its backslashes, reviving the bug this module just fixed in a corner.
        The ``é:`` cases pin the ASCII half of the rule specifically: a
        Unicode letter is still a letter, so ``isalpha()`` alone would let it
        through.
        """
        assert _shorten_status_path("/:foo/My Dir", home="/:foo") == "~/My Dir"
        assert _shorten_status_path("/:FOO/dir", home="/:foo") == "/:FOO/dir"
        assert not _status_source_matches_project_root("/:foo\\bar/.memtomem/notes", "/:foo/bar")

        assert _shorten_status_path("é:/FOO/dir", home="é:/foo") == "é:/FOO/dir"
        assert not _status_source_matches_project_root("é:/foo\\bar/.memtomem/notes", "é:/foo/bar")

    def test_hand_registered_project_source_is_prioritized(self) -> None:
        current_root = "/work/current"
        current_source = f"{current_root}/.memtomem/notes"
        other_sources = [f"/work/project-{i}/.memtomem/memories.local" for i in range(8)]

        lines = _status_source_lines(
            "Project sources",
            [*other_sources, current_source],
            group_providers=False,
            priority_root=current_root,
        )

        assert lines[1].text == f"  - {current_source}"
        assert lines[-1].text == "  … (+1 more; use `mm status --json`)"

    def test_posix_backslash_in_a_directory_name_is_not_a_separator(self) -> None:
        """``\\`` is a legal POSIX filename character, not a path separator.

        Folding it would render a real directory as a different, non-existent
        nested path in the report people paste into bug reports.
        """
        assert _shorten_status_path("/home/alice/my\\dir", home="/home/alice") == "~/my\\dir"
        assert _status_source_project_root("/work/my\\dir/.memtomem/notes") == "/work/my\\dir"
        assert _status_source_matches_project_root("/work/my\\dir/.memtomem/notes", "/work/my\\dir")
        assert not _status_source_matches_project_root(
            "/work/my\\dir/.memtomem/notes", "/work/my/dir"
        )

    @pytest.mark.parametrize(
        ("path", "home", "expected"),
        [
            ("/Users/alice/notes", "/Users/alice", "~/notes"),
            ("/Users/alice2/notes", "/Users/alice", "/Users/alice2/notes"),
            (
                r"C:\Users\Alice\Notes",
                r"c:\users\alice",
                r"~\Notes",
            ),
            (r"D:\Notes", r"C:\Users\alice", r"D:\Notes"),
        ],
    )
    def test_home_contraction_is_boundary_and_windows_safe(
        self, path: str, home: str, expected: str
    ) -> None:
        assert _shorten_status_path(path, home=home) == expected


class TestStatusReadOnlyRoots:
    """``indexing.read_only_memory_dirs`` is reported like the other tiers (#2519).

    Those roots are discovered, watched, indexed and searched like
    ``memory_dirs``, so ``mm status`` is where a user confirms one is
    registered — and the bare ``mm index`` hint (#2505) sends them there.
    """

    @staticmethod
    def _data(*, read_only: list[str] | None) -> dict:
        # Three distinct paths, one per tier, so a renderer that reads the
        # wrong key cannot pass.
        config: dict = {
            "storage_backend": "sqlite",
            "db_path": "/opt/mm/memtomem.db",
            "embedding": {"provider": "none", "model": None, "dimension": 0},
            "top_k": 10,
            "rrf_k": 60,
            "watcher_backend": "native",
            "memory_dirs": ["/opt/user-notes"],
            "project_memory_dirs": ["/work/app/.memtomem/memories"],
        }
        if read_only is not None:
            config["read_only_memory_dirs"] = read_only
        return {
            "config": config,
            "runtime": {"cwd": "/work/app", "project_context_root": None},
            "index": {
                "total_chunks": 0,
                "total_sources": 0,
                "orphaned_sources": 0,
                "dense_coverage": None,
            },
            "immutable": {},
            "warnings": [],
        }

    def test_group_renders_inside_runtime_context_after_project_sources(self) -> None:
        lines = iter_status_lines(self._data(read_only=["/srv/vault"]))
        rendered = [line.text for line in lines]
        project_header = rendered.index("Project sources: 1")

        assert rendered[project_header + 1] == "  - /work/app/.memtomem/memories"
        assert rendered[project_header + 2] == "Read-only roots: 1"
        assert rendered[project_header + 3] == "  - /srv/vault"
        assert lines[project_header + 4].role == "blank"

    @pytest.mark.parametrize("read_only", [None, []], ids=["key-absent", "empty"])
    def test_group_is_omitted_when_no_root_is_configured(self, read_only: list[str] | None) -> None:
        rendered = [line.text for line in iter_status_lines(self._data(read_only=read_only))]

        assert not any(text.startswith("Read-only roots") for text in rendered)
        project_header = rendered.index("Project sources: 1")
        assert rendered[project_header + 2] == ""

    def test_collector_publishes_resolved_roots(self, tmp_path: Path) -> None:
        """The published entry is canonical, not the spelling in the config.

        Registered through a symlink alias: ``tmp_path`` is already a realpath,
        so a plain path would pass even if the collector skipped ``resolve()``.
        """
        import asyncio

        from memtomem.server.context import AppContext

        vault = tmp_path / "vault"
        vault.mkdir()
        alias = tmp_path / "vault-alias"
        try:
            alias.symlink_to(vault, target_is_directory=True)
        except (OSError, NotImplementedError):  # pragma: no cover - platform dependent
            pytest.skip("symlink creation is not permitted here")
        comp = _mock_components(
            config=Mem2MemConfig(indexing={"read_only_memory_dirs": [str(alias)]}),
        )

        data = asyncio.run(collect_status_report(AppContext.from_components(comp)))

        assert data["config"]["read_only_memory_dirs"] == [str(vault.resolve())]

    def test_collector_publishes_empty_list_when_unset(self) -> None:
        import asyncio

        from memtomem.server.context import AppContext

        comp = _mock_components()
        data = asyncio.run(collect_status_report(AppContext.from_components(comp)))

        assert data["config"]["read_only_memory_dirs"] == []

    def test_mm_status_text_and_json_list_the_root(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        vault = tmp_path / "vault"
        vault.mkdir()
        comp = _mock_components(
            config=Mem2MemConfig(indexing={"read_only_memory_dirs": [str(vault)]}),
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        text = runner.invoke(cli, ["status"])
        assert text.exit_code == 0, text.output
        rendered = text.stdout.splitlines()
        header = rendered.index("Read-only roots: 1")
        assert rendered[header + 1] == f"  - {_shorten_status_path(str(vault.resolve()))}"

        as_json = runner.invoke(cli, ["status", "--json"])
        assert as_json.exit_code == 0, as_json.output
        data = json.loads(as_json.stdout)
        assert data["config"]["read_only_memory_dirs"] == [str(vault.resolve())]


class TestStatusMcpParity:
    """``mm status`` and the MCP ``mem_status`` tool must render identical text.

    Both go through ``format_status_report`` today, but a future refactor
    that wraps ``mem_status``'s response (e.g. JSON envelope, prefix line)
    or that has the CLI ``.strip()`` the helper output would silently
    diverge the two surfaces — and the README sells them as equivalent.
    Cheap pin: invoke each path with the same mock components and compare
    the rendered string.
    """

    def test_cli_output_matches_mem_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Sync test on purpose: the CLI spawns its own ``asyncio.run`` inside
        # the click handler, so an ``async def`` test (asyncio AUTO mode)
        # would nest event loops and fail with ``cannot be called from a
        # running event loop``. Drive the MCP side with its own
        # ``asyncio.run`` call instead.
        import asyncio
        from types import SimpleNamespace as NS

        from memtomem.server.context import AppContext
        from memtomem.server.tools.status_config import mem_status

        comp = _mock_components(total_chunks=11, total_sources=4)

        # MCP path: build a fake ``ctx`` whose ``request_context.lifespan_context``
        # is the AppContext, then call ``mem_status`` directly. Same plumbing
        # FastMCP uses at runtime; ``ensure_initialized`` is a no-op for
        # ``from_components`` contexts (components already populated).
        mcp_ctx = NS(request_context=NS(lifespan_context=AppContext.from_components(comp)))
        mcp_text = asyncio.run(mem_status(mcp_ctx))

        # CLI path: same mock components funneled through ``cli_components``.
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        runner = CliRunner()
        cli_result = runner.invoke(cli, ["status"])
        assert cli_result.exit_code == 0, cli_result.output

        # ``click.echo`` appends a trailing newline; the MCP wrapper does not.
        assert cli_result.output.rstrip("\n") == mcp_text


class TestStatusUnconfigured:
    """Without a ``~/.memtomem/config.json`` the command should fail loudly,
    not silently bootstrap a fresh DB. ``cli_components`` raises a
    ``ClickException`` in that case; the wrapper must let it propagate."""

    def test_missing_config_yields_clickexception(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Point the cached module-level config path at an empty tmp dir so
        # the existence check fails deterministically.
        monkeypatch.setattr(
            "memtomem.cli._bootstrap._CONFIG_PATH", tmp_path / "no-such-config.json"
        )

        result = runner.invoke(cli, ["status"])
        assert result.exit_code != 0
        assert "not configured" in result.output
        assert "mm init" in result.output


class TestStatusTextPin:
    """Byte-level pin of the rendered report for a maxed-out fixture.

    The #1615 refactor split ``format_status_report`` into
    ``collect_status_report`` + ``render_status_report``. This literal is
    the canonical text-shape regression net for the report, including the
    intentional compact source layout. Update it deliberately, never just
    to make a diff pass.
    """

    def test_full_report_matches_captured_literal(self, tmp_path: Path) -> None:
        import asyncio

        from memtomem.server.context import AppContext
        from memtomem.server.tools.status_config import format_status_report

        present = tmp_path / "present.md"
        present.write_text("hi")
        project_source = tmp_path / "project" / ".memtomem" / "memories.local"
        comp = _mock_components(
            total_chunks=53,
            total_sources=25,
            source_files=[Path("/nonexistent/a.md"), Path("/nonexistent/b.md"), present],
            stored_embedding_info={"provider": "onnx", "model": "bge-m3", "dimension": 1024},
            embedding_mismatch={
                "stored": {"provider": "ollama", "model": "bge-m3", "dimension": 1024},
                "configured": {"provider": "ollama", "model": "nomic", "dimension": 768},
            },
            dense_coverage={"total": 53, "with_dense": 21},
            vector_count=21,
            config=Mem2MemConfig(
                storage={"sqlite_path": "/opt/mm/memtomem.db"},
                scheduler={"enabled": True},
                indexing={"project_memory_dirs": [project_source]},
            ),
        )

        text = asyncio.run(format_status_report(AppContext.from_components(comp)))

        # Resolve exactly like collect_status_report, then apply the same
        # presentation-only home contraction as the human report.
        cwd_display = _shorten_status_path(str(Path.cwd().resolve()))
        project_source_display = _shorten_status_path(str(project_source.resolve()))
        expected = f"""\
memtomem Status
==============
Storage:   sqlite
DB path:   {Path("/opt/mm/memtomem.db").expanduser().resolve()}
Embedding: onnx / bge-m3
Dimension: 1024
Top-K:     10
RRF k:     60
RRF weights: [1.0, 1.0]
BM25 candidates: 50
Dense candidates: 50
Watcher:   {effective_watcher_backend(comp.config.indexing)}
LLM:       off
Reranker:  off

Remote inference endpoints
--------------------------
  none configured
  Not covered: Langfuse session tracing, webhooks, and content returned to the connected MCP client.

Runtime context
---------------
CWD:             {cwd_display}
Project root:    (none registered for CWD)
Keyword search:  unicode61
User sources:    1
  - {Path("~") / ".memtomem" / "memories"}
Project sources: 1
  - {project_source_display}

Index stats
-----------
Total chunks:  53
Source files:  25 (2 orphaned — run `mm gc orphan-sources`)
Dense vectors: 21/53 (39.6%)  (partial dense coverage — some chunks BM25-only)

Immutable fields (set once at init)
------------------------------------
embedding.provider:  none
embedding.model:     (unset)
embedding.dimension: 0
search.tokenizer:    unicode61
storage.backend:     sqlite
  -> To change: re-run `mm init` for provider/tokenizer/backend, or `mm embedding-reset` to switch embedder (re-index required).

Warnings
--------
- kind:       scheduler_watchdog_disabled
  detail:     scheduler.enabled=True but health_watchdog.enabled=False
  fix:        set health_watchdog.enabled=True (scheduler rides its tick)
- kind:       embedding_dim_mismatch
  stored:     ollama/bge-m3 (1024d)
  configured: ollama/nomic (768d)
  chunks:     53
  vectors:    21
  detail:     Reset drops 21 vector row(s); 53 chunk(s) stay but need `mm index --force <path>` to re-embed.
  fix:        uv run mm embedding-reset --mode apply-current
  doc:        docs/guides/configuration.md#reset-flow"""
        assert text == expected


class TestStatusJson:
    """``mm status --format json`` / ``--json`` — CONTRIBUTING read-command
    contract: stable payload keys, ``{"error": ...}`` + exit 1 on handled
    failure, and byte-parity between the alias and the long form."""

    def test_json_payload_has_stable_keys(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            total_chunks=42,
            total_sources=7,
            embedding_mismatch={
                "stored": {"provider": "ollama", "model": "bge-m3", "dimension": 1024},
                "configured": {"provider": "ollama", "model": "nomic", "dimension": 768},
            },
            dense_coverage={"total": 42, "with_dense": 21},
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output

        data = json.loads(result.output)
        assert set(data) == {"config", "runtime", "index", "immutable", "warnings", "inference"}
        assert data["inference"] == {
            "llm": {"enabled": False, "provider": "ollama"},
            "rerank": {"enabled": False, "provider": "fastembed"},
            "remote_endpoints": [],
        }
        assert set(data["runtime"]) == {
            "cwd",
            "project_context_root",
            "project_context_source",
            "keyword_tokenizer",
        }
        assert data["runtime"]["keyword_tokenizer"] == "unicode61"
        assert data["runtime"]["cwd"] == str(Path.cwd().resolve())
        assert data["index"]["total_chunks"] == 42
        assert data["index"]["dense_coverage"] == {
            "with_dense": 21,
            "total": 42,
            "percent": 50.0,
            "state": "partial",
        }
        # Warnings keep the stable key schema advertised by mem_status,
        # with stored/configured as structured sub-objects.
        (warning,) = data["warnings"]
        assert warning["kind"] == "embedding_dim_mismatch"
        assert warning["stored"] == {"provider": "ollama", "model": "bge-m3", "dimension": 1024}
        assert warning["configured"] == {"provider": "ollama", "model": "nomic", "dimension": 768}
        assert warning["fix"] == "uv run mm embedding-reset --mode apply-current"
        assert warning["doc"] == "docs/guides/configuration.md#reset-flow"
        # #2424: the mocked store has no ``get_vector_count``, so the
        # vector count is unknown rather than a fabricated 0.
        assert warning["chunks"] == 42
        assert warning["vectors"] is None
        assert warning["detail"] == (
            "Reset drops all vector rows; 42 chunk(s) stay but need "
            "`mm index --force <path>` to re-embed."
        )

    @pytest.mark.parametrize(
        ("total_chunks", "vector_count", "with_dense", "detail"),
        [
            # Orphan vectors: the reset drops raw ``chunks_vec`` rows, so the
            # count must not collapse to ``dense_coverage["with_dense"]``.
            (
                10,
                12,
                10,
                "Reset drops 12 vector row(s); 10 chunk(s) stay but need "
                "`mm index --force <path>` to re-embed.",
            ),
            # BM25-only content: nothing destroyed, but chunks still need embedding.
            (
                5,
                0,
                0,
                "Reset drops 0 vector row(s); 5 chunk(s) stay but need "
                "`mm index --force <path>` to re-embed.",
            ),
            (0, 0, 0, "Reset drops 0 vector row(s); no chunks to re-index."),
            # Zero chunks does not mean zero vectors: orphans are still dropped.
            (0, 3, 0, "Reset drops 3 vector row(s); no chunks to re-index."),
            # Unknown count on an empty store must not claim nothing is dropped.
            (0, None, 0, "Reset drops all vector rows; no chunks to re-index."),
        ],
    )
    def test_mismatch_warning_reports_reset_cost(
        self,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        total_chunks: int,
        vector_count: int | None,
        with_dense: int,
        detail: str,
    ) -> None:
        comp = _mock_components(
            total_chunks=total_chunks,
            embedding_mismatch={
                "stored": {"provider": "ollama", "model": "bge-m3", "dimension": 1024},
                "configured": {"provider": "ollama", "model": "nomic", "dimension": 768},
            },
            dense_coverage={"total": total_chunks, "with_dense": with_dense},
            vector_count=vector_count,
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.stdout)["warnings"]
        assert (warning["chunks"], warning["vectors"], warning["detail"]) == (
            total_chunks,
            vector_count,
            detail,
        )
        assert warning["fix"] == "uv run mm embedding-reset --mode apply-current"

    def test_mismatch_warning_vector_count_failure_is_unknown(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            total_chunks=3,
            embedding_mismatch={
                "stored": {"provider": "ollama", "model": "bge-m3", "dimension": 1024},
                "configured": {"provider": "ollama", "model": "nomic", "dimension": 768},
            },
        )
        comp.storage.get_vector_count = AsyncMock(side_effect=RuntimeError("no chunks_vec"))
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "  vectors:    (unknown)\n" in result.output

    def test_json_flag_matches_format_json(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=3, total_sources=2)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        via_flag = runner.invoke(cli, ["status", "--json"])
        via_format = runner.invoke(cli, ["status", "--format", "json"])

        assert via_flag.exit_code == 0, via_flag.output
        assert via_flag.output == via_format.output

    def test_json_keeps_every_absolute_source_path(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        user_sources = [tmp_path / f"user-{i}" for i in range(10)]
        project_sources = [tmp_path / f"project-{i}" for i in range(3)]
        comp = _mock_components(
            config=Mem2MemConfig(
                indexing={
                    "memory_dirs": user_sources,
                    "project_memory_dirs": project_sources,
                }
            )
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["config"]["memory_dirs"] == [str(path.resolve()) for path in user_sources]
        assert data["config"]["project_memory_dirs"] == [
            str(path.resolve()) for path in project_sources
        ]

    def test_json_output_is_never_styled(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"], color=True)

        assert result.exit_code == 0, result.output
        assert "\x1b[" not in result.output

    def test_json_dense_coverage_null_when_method_missing(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["index"]["dense_coverage"] is None

    def test_json_error_shape_when_unconfigured(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setattr(
            "memtomem.cli._bootstrap._CONFIG_PATH", tmp_path / "no-such-config.json"
        )

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 1, result.output
        data = json.loads(result.output)
        assert set(data) == {"error"}
        assert "not configured" in data["error"]

    def test_scheduler_warning_keys_have_no_doc(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # ``doc`` is optional per the mem_status docstring — this warning
        # kind ships without one, and JSON consumers must not assume it.
        comp = _mock_components(
            total_chunks=1,
            total_sources=1,
            config=Mem2MemConfig(scheduler={"enabled": True}),
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.output)["warnings"]
        assert set(warning) == {"kind", "detail", "fix"}
        assert warning["kind"] == "scheduler_watchdog_disabled"

    def test_mmr_without_dense_emits_warning(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # #1619: explicitly enabled MMR with dense retrieval off silently
        # disables diversity re-ranking — mem_status must say so. Also
        # covers text rendering: the generic warning renderer needs no
        # changes for a new kind.
        comp = _mock_components(
            total_chunks=1,
            total_sources=1,
            config=Mem2MemConfig(mmr={"enabled": True}, search={"enable_dense": False}),
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.output)["warnings"]
        assert set(warning) == {"kind", "detail", "fix"}
        assert warning["kind"] == "mmr_disabled_no_dense"
        assert "search.enable_dense=False" in warning["detail"]
        assert "mmr.enabled=False" in warning["fix"]

        text = runner.invoke(cli, ["status"])
        assert text.exit_code == 0, text.output
        assert "- kind:       mmr_disabled_no_dense" in text.output

    def test_mmr_enabled_with_dense_no_warning(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(
            total_chunks=1,
            total_sources=1,
            config=Mem2MemConfig(mmr={"enabled": True}),
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["warnings"] == []

    def test_json_unexpected_error_keeps_nonzero_exit(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Only classified failures become the exit-1 {"error": ...} shape;
        # programmer errors must stay loud so scripts/CI see a crash, not
        # a handled failure (CONTRIBUTING: "Unhandled exceptions ... also
        # surface nonzero through Click").
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(side_effect=RuntimeError("boom"))
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code != 0
        assert result.stdout == ""
        assert "boom" in result.stderr

    @staticmethod
    def _fail_storage_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exc: Exception) -> None:
        # Drive the real ``cli_components``: a config file exists, then
        # ``create_components`` raises the way a failed storage open does.
        config_path = tmp_path / "config.json"
        config_path.write_text("{}", encoding="utf-8")
        monkeypatch.setattr("memtomem.cli._bootstrap._CONFIG_PATH", config_path)

        async def fail(*args: object, **kwargs: object) -> None:
            raise exc

        monkeypatch.setattr("memtomem.server.component_factory.create_components", fail)

    @pytest.mark.parametrize(
        ("exc", "fragment"),
        [
            (SchemaDowngradeError("schema 9 > 8"), "`mm upgrade`"),
            # Subclass of SchemaDowngradeError with its own hint (#2564).
            (SchemaMigrationBlockedError("older servers are running"), "older memtomem server"),
            # The open-time lock shape: _classify_startup_error wraps the
            # raw SQLite error before it leaves the storage layer. It gets the
            # locked hint, not the generic "run `mm status`" one (#2589).
            (
                StorageStartupError(reason_code="storage_locked", stage="open"),
                "another process is writing",
            ),
            # The storage layer's catch-all: it wraps every open-time failure,
            # a defect included, so the envelope is deliberate here — text
            # mode prints this same wrapped message.
            (
                StorageStartupError(reason_code="storage_unavailable", stage="schema"),
                "storage backend error",
            ),
        ],
    )
    def test_json_error_when_storage_open_fails(
        self,
        runner: CliRunner,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        exc: Exception,
        fragment: str,
    ) -> None:
        # #2575: these used to bypass the JSON branch and print a plain
        # Click error on stderr, leaving stdout empty.
        self._fail_storage_open(monkeypatch, tmp_path, exc)

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 1, result.output
        data = json.loads(result.stdout)
        assert set(data) == {"error"}
        message, hint = data["error"].split("\n  Hint: ")
        assert message == str(exc)
        assert fragment in hint
        assert result.stderr == ""

    def test_format_json_long_form_gets_the_same_envelope(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._fail_storage_open(monkeypatch, tmp_path, SchemaDowngradeError("schema 9 > 8"))

        result = runner.invoke(cli, ["status", "--format", "json"])

        assert result.exit_code == 1, result.output
        assert "`mm upgrade`" in json.loads(result.stdout)["error"]

    def test_text_mode_open_failure_stays_a_click_error(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._fail_storage_open(monkeypatch, tmp_path, SchemaDowngradeError("schema 9 > 8"))

        result = runner.invoke(cli, ["status"])

        assert result.exit_code == 1
        assert result.stdout == ""
        assert "Error: schema 9 > 8" in result.stderr
        assert "Hint:" in result.stderr

    def test_json_error_when_query_hits_locked_db(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The runtime lock shape: storage opened, then a query raised the
        # raw sqlite3 error. Take a real one (SQLITE_BUSY) from a second
        # connection. The patched cli_components keeps the mock's teardown
        # out of the way so it cannot mask the error under test.
        db_path = tmp_path / "locked.db"
        holder = sqlite3.connect(db_path, timeout=0)
        waiter = sqlite3.connect(db_path, timeout=0)
        try:
            holder.execute("CREATE TABLE t (x)")
            holder.commit()
            holder.execute("BEGIN EXCLUSIVE")
            with pytest.raises(sqlite3.OperationalError) as info:
                waiter.execute("SELECT * FROM t")
        finally:
            waiter.close()
            holder.close()
        assert info.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(side_effect=info.value)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 1, result.output
        message, hint = json.loads(result.stdout)["error"].split("\n  Hint: ")
        assert message == "database is locked"
        assert hint.startswith("another process is writing")

    def test_json_error_for_a_full_disk(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # SQLITE_FULL is environmental but has no hint; a real one needs a
        # full filesystem, so stamp the code SQLite would set.
        exc = sqlite3.OperationalError("database or disk is full")
        exc.sqlite_errorcode = sqlite3.SQLITE_FULL
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(side_effect=exc)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 1, result.output
        assert json.loads(result.stdout) == {"error": "database or disk is full"}

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT no_such_column FROM sqlite_master",
            # A defect whose message contains an environmental word must
            # still stay loud: classification is by result code, not text.
            "SELECT readonly FROM sqlite_master",
        ],
    )
    def test_sqlite_query_defect_is_not_classified(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch, sql: str
    ) -> None:
        # SQLite raises OperationalError for query defects too. A real one
        # (SQLITE_ERROR) must stay loud, unlike the lock above.
        conn = sqlite3.connect(":memory:")
        try:
            with pytest.raises(sqlite3.OperationalError) as info:
                conn.execute(sql)
        finally:
            conn.close()
        assert info.value.sqlite_errorcode == sqlite3.SQLITE_ERROR
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(side_effect=info.value)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code != 0
        assert result.stdout == ""
        assert "no such column" in result.stderr

    def test_sqlite_error_without_a_result_code_is_not_classified(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No result code means no classification, whatever the message says.
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(
            side_effect=sqlite3.OperationalError("database is locked")
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code != 0
        assert result.stdout == ""
        assert "database is locked" in result.stderr

    def test_sqlite_programming_error_is_not_classified(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Only OperationalError is an environmental SQLite failure; a
        # ProgrammingError is a code defect and must stay loud.
        comp = _mock_components(total_chunks=1, total_sources=1)
        comp.storage.get_stats = AsyncMock(
            side_effect=sqlite3.ProgrammingError("Incorrect number of bindings")
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code != 0
        assert result.stdout == ""
        assert "Incorrect number of bindings" in result.stderr


class TestConcurrentWriters:
    """#1935: ``concurrent_server_writers`` warning from the instance registry.

    The registry seams (``_store_digest_for`` / ``_enumerate_live_instances``)
    are monkeypatched — the real registry's cross-process behavior is covered
    by ``test_instance_registry.py``; these tests pin the warning contract:
    procid grouping, scalar-only values, no paths/digests in the payload,
    fail-open silence, and the CLI/MCP-shared rendering.
    """

    @staticmethod
    def _seed(monkeypatch, instances, *, complete: bool = True, digest: str | None = "d" * 16):
        from memtomem._instance_registry import EnumerationResult
        from memtomem.server.tools import status_config

        monkeypatch.setattr(status_config, "_store_digest_for", lambda _p: digest)
        monkeypatch.setattr(
            status_config,
            "_enumerate_live_instances",
            lambda _d: EnumerationResult(tuple(instances), complete),
        )

    @staticmethod
    def _info(pid: int, ppid: int, procid: str):
        from memtomem._instance_registry import InstanceInfo

        return InstanceInfo(
            pid=pid, ppid=ppid, digest="d" * 16, procid=procid, path=Path(f"/x/{pid}")
        )

    def test_two_processes_emit_warning_with_stable_keys(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(monkeypatch, [self._info(100, 1, "aaaaaaaa"), self._info(200, 2, "bbbbbbbb")])

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.output)["warnings"]
        assert set(warning) == {"kind", "detail", "fix", "doc"}
        assert warning["kind"] == "concurrent_server_writers"
        assert "pids 100, 200" in warning["detail"]
        assert "multiple editor sessions" in warning["detail"]
        assert warning["doc"] == "docs/guides/mcp-clients.md#one-server-at-a-time"
        # Induced gates (#1929): scalar-only values (the generic text
        # renderer KeyErrors on non-embedding dicts), and no filesystem
        # paths / store digests on the wire.
        assert all(isinstance(v, str) for v in warning.values())
        assert "/" not in warning["detail"]
        assert "d" * 16 not in json.dumps(warning)

        text = runner.invoke(cli, ["status"])
        assert text.exit_code == 0, text.output
        assert "- kind:       concurrent_server_writers" in text.output

    def test_unanimous_ppid_adds_same_parent_observation(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(monkeypatch, [self._info(100, 7, "aaaaaaaa"), self._info(200, 7, "bbbbbbbb")])

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.output)["warnings"]
        assert set(warning) == {"kind", "detail", "fix", "doc", "same_parent"}
        assert warning["same_parent"] == "true"  # scalar string, not bool
        assert warning["detail"].endswith("All entries recorded the same parent PID.")
        # Observation only — the issue-title cause never appears as a
        # machine value (it would accuse legitimate multi-session users).
        assert "duplicate_client_registration" not in json.dumps(warning)

        text = runner.invoke(cli, ["status"])
        assert text.exit_code == 0, text.output
        assert "same_parent: true" in text.output

    def test_equal_pids_different_procids_are_two_processes(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # pid-namespace collision: same recorded pid, distinct procids —
        # grouping is procid-based, and the pid list keeps one entry per
        # group (repeats allowed).
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(monkeypatch, [self._info(123, 1, "aaaaaaaa"), self._info(123, 2, "bbbbbbbb")])

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        (warning,) = json.loads(result.output)["warnings"]
        assert "2 live memtomem-server processes (pids 123, 123)" in warning["detail"]

    def test_one_process_two_registrations_no_warning(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two flagged contexts in one process share a procid → one group.
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(monkeypatch, [self._info(100, 1, "aaaaaaaa"), self._info(100, 1, "aaaaaaaa")])

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["warnings"] == []

    def test_single_instance_no_warning(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(monkeypatch, [self._info(100, 1, "aaaaaaaa")])

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["warnings"] == []

    def test_incomplete_enumeration_fails_open(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # complete=False is a lower bound, not evidence — never warn on it.
        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        self._seed(
            monkeypatch,
            [self._info(100, 1, "aaaaaaaa"), self._info(200, 2, "bbbbbbbb")],
            complete=False,
        )

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["warnings"] == []

    def test_missing_store_digest_skips_probe(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.server.tools import status_config

        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(status_config, "_store_digest_for", lambda _p: None)

        def _boom(_digest):
            raise AssertionError("enumeration must not run without a digest")

        monkeypatch.setattr(status_config, "_enumerate_live_instances", _boom)

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["warnings"] == []

    def test_probe_failure_leaves_report_intact(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from memtomem.server.tools import status_config

        comp = _mock_components(total_chunks=1, total_sources=1)
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))
        monkeypatch.setattr(status_config, "_store_digest_for", lambda _p: "d" * 16)

        def _boom(_digest):
            raise RuntimeError("registry exploded")

        monkeypatch.setattr(status_config, "_enumerate_live_instances", _boom)

        result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["warnings"] == []
        assert data["index"]["total_chunks"] == 1


class TestStatusReportNeutralisesControlCharacters:
    """#2410 — no report value can forge a row or reach the terminal intact.

    Every value in the report is text the code did not write: a ``config.d``
    fragment name and a pydantic message in the ``config_section_rejected``
    warning, provider/model names off the store and the config, resolved
    ``memory_dirs`` entries. ``StatusLine`` scrubs the three rendered parts,
    so these pins cover the warning block *and* the rows around it; the
    structured surface keeps the real bytes (last test).
    """

    # A fragment name that really is creatable on POSIX — the reproduction in
    # ``test_cli_config_load_diagnostics.py`` writes this exact filename — and
    # a reason built from the file's own values.
    FORGED_PATH = "/x/10-a\nforged\x1b[2J.json"
    FORGED_ERROR = "bad\x1b[31m"

    @staticmethod
    def _data(
        *,
        warnings: list[dict] | None = None,
        project_memory_dirs: list[str] | None = None,
        model: str = "bge-m3",
    ) -> dict:
        """A minimal ``collect_status_report``-shaped dict.

        Built by hand rather than collected: the hostile values have to sit in
        a specific field, and ``collect_status_report`` would need a rejected
        config layer and a store to produce them.
        """
        return {
            "config": {
                "storage_backend": "sqlite",
                "db_path": "/opt/mm/memtomem.db",
                "embedding": {"provider": "onnx", "model": model, "dimension": 1024},
                "top_k": 10,
                "rrf_k": 60,
                "rrf_weights": [1.0, 1.0],
                "bm25_candidates": 50,
                "dense_candidates": 50,
                "watcher_backend": "native",
                "memory_dirs": [],
                "project_memory_dirs": list(project_memory_dirs or []),
                "tokenizer": "simple",
            },
            "runtime": {"cwd": "/work", "project_context_root": None},
            "index": {
                "total_chunks": 1,
                "total_sources": 1,
                "orphaned_sources": 0,
                "dense_coverage": None,
            },
            "immutable": {"embedding.model": model},
            "warnings": list(warnings or []),
        }

    def _rejected_section_warning(self) -> dict:
        return {
            "kind": "config_section_rejected",
            "section": "embedding",
            "path": self.FORGED_PATH,
            "error": self.FORGED_ERROR,
            "fix": "fix it",
        }

    @staticmethod
    def _warnings_block(text: str) -> str:
        return text[text.index("Warnings") :]

    def test_a_warning_value_cannot_forge_a_row_or_break_the_columns(self) -> None:
        """The whole block, compared literally.

        A substring assertion would pass while the newline still split the
        ``path`` row in two — the forged half contains the searched text just
        as well. The literal pins the physical row count and the ``ljust``
        columns at once.
        """
        data = self._data(warnings=[self._rejected_section_warning()])

        block = self._warnings_block(render_status_report(data))

        assert block == (
            "Warnings\n"
            "--------\n"
            "- kind:       config_section_rejected\n"
            "  section:    embedding\n"
            "  path:       /x/10-a\\x0aforged\\x1b[2J.json\n"
            "  error:      bad\\x1b[31m\n"
            "  fix:        fix it"
        )

    def test_the_embedding_mismatch_subdict_is_escaped_too(self) -> None:
        """The ``dict`` arm composes its own string — it needs the same cover.

        ``stored``/``configured`` render as ``provider/model (Nd)`` through a
        separate branch, and both names come from outside the code (the store
        and the config). A fix applied only to the ``str(value)`` arm would
        leave this one raw.
        """
        warning = {
            "kind": "embedding_dim_mismatch",
            "stored": {"provider": "onnx", "model": "bge\x1b[31m", "dimension": 1024},
            "configured": {"provider": "ollama\nforged", "model": "e5", "dimension": 384},
            "fix": "uv run mm embedding-reset --mode apply-current",
        }

        block = self._warnings_block(render_status_report(self._data(warnings=[warning])))

        assert block == (
            "Warnings\n"
            "--------\n"
            "- kind:       embedding_dim_mismatch\n"
            "  stored:     onnx/bge\\x1b[31m (1024d)\n"
            "  configured: ollama\\x0aforged/e5 (384d)\n"
            "  fix:        uv run mm embedding-reset --mode apply-current"
        )

    def test_the_styled_surface_is_covered_and_not_only_the_plain_one(self) -> None:
        """The default ``mm status`` path styles the parts, not the joined text.

        ``_style_status_lines`` reads ``key``/``value``/``suffix`` for the
        ``kv`` and ``immutable_kv`` rows, so a scrub applied in
        ``StatusLine.text`` would leave the coloured output — what a terminal
        without ``NO_COLOR`` actually gets — carrying the escape. Hence the
        hostile ``model``, which lands on two ``kv``/``immutable_kv`` rows: a
        warning row alone could not see that mutation, because warning rows
        are the plain ``else`` branch and *are* rendered from ``text``.

        The parity assertion is what detects it: ``click.unstyle`` strips a
        complete CSI sequence, so it would delete ``ESC[2J`` from the styled
        side only and the two renderings would stop agreeing.
        """
        data = self._data(
            warnings=[self._rejected_section_warning()],
            model="bge\x1b[2Jm3",
        )

        styled = _style_status_lines(iter_status_lines(data))

        assert "\x1b[2J" not in click.unstyle(styled)
        assert "\\x1b[2J" in click.unstyle(styled)
        assert click.unstyle(styled) == render_status_report(data)

    def test_a_source_row_outside_the_warning_block_is_covered(self) -> None:
        """The rows around the block carry outside text as well.

        ``project_memory_dirs`` is a resolved path list; a POSIX directory
        name may contain a newline. One entry, so no grouping or truncation
        stands between the value and the rendered row.
        """
        hostile = "/work/p/.memtomem/a\nforged\x1b[2Jnotes"
        data = self._data(project_memory_dirs=[hostile])

        rendered = [line.text for line in iter_status_lines(data)]
        header = rendered.index("Project sources: 1")

        assert rendered[header + 1] == "  - /work/p/.memtomem/a\\x0aforged\\x1b[2Jnotes"
        assert not any("\x1b" in line or "\n" in line for line in rendered)

    def test_a_lone_surrogate_model_renders_rather_than_raising(self) -> None:
        """A value with no filesystem-byte spelling must still render.

        ``json.loads('"\\ud800"')`` yields a lone surrogate, ``EmbeddingConfig``
        accepts it as ``model``, and it reaches two rows. On POSIX, escaping it
        by filesystem bytes raises ``UnicodeEncodeError``, which would take the
        whole report down rather than one value with it.

        What the escape *spells* is a filesystem-encoding question and is
        pinned in ``test_runtime_paths.py``; asserting a spelling here would
        only assert POSIX. What this owes is that the report renders, that no
        row carries the raw surrogate, and that both rows carrying the model
        still show it — escaped, not quietly dropped, which "printable and no
        surrogate" would accept on its own. Which escape token appears is the
        platform's business, so either is allowed.
        """
        data = self._data(model="e5-\ud800")

        rendered = [line.text for line in iter_status_lines(data)]
        model_rows = [
            row for row in rendered if row.startswith(("Embedding: ", "embedding.model:"))
        ]

        assert len(model_rows) == 2
        assert all(row.isprintable() for row in model_rows)
        assert all("e5-" in row for row in model_rows)
        assert all(("\\x" in row or "\\u" in row) for row in model_rows)
        assert not any("\ud800" in row for row in rendered)

    def test_every_rendered_part_is_covered_not_only_the_value(self) -> None:
        """All three parts, at the dataclass, because all three are rendered.

        No report row puts outside text in ``key`` or ``suffix`` today — the
        column-padded keys and the composed suffixes are this module's own
        literals — so nothing above would notice if the scrub narrowed to
        ``value``. The choke point is the promise; pin it where it is made.
        """
        line = StatusLine("kv", key="k\x1b[2J: ", value="v\nforged", suffix=" (x\x07)")

        assert (line.key, line.value, line.suffix) == (
            "k\\x1b[2J: ",
            "v\\x0aforged",
            " (x\\x07)",
        )

    def test_the_json_surface_keeps_the_real_bytes(
        self, runner: CliRunner, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--json`` is a data contract, so it must NOT be scrubbed.

        This one passes with or without the text-side escaping — that is the
        point of it. It goes red if the neutralisation is ever moved down into
        ``collect_status_report``, which would corrupt every structured
        consumer to fix a terminal.
        """
        comp = _mock_components(
            total_chunks=1,
            total_sources=1,
            embedding_mismatch={
                "stored": {"provider": "onnx", "model": "bge\x1b[31m", "dimension": 1024},
                "configured": {"provider": "ollama\nforged", "model": "e5", "dimension": 384},
            },
        )
        monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", _patched_cli_components(comp))

        result = runner.invoke(cli, ["status", "--json"])

        assert result.exit_code == 0, result.output
        warning = json.loads(result.stdout)["warnings"][0]
        assert warning["stored"]["model"] == "bge\x1b[31m"
        assert warning["configured"]["provider"] == "ollama\nforged"


class TestStatusRemoteInference:
    """The report names every configured remote inference endpoint."""

    @staticmethod
    def _report(config: Mem2MemConfig) -> tuple[dict, str]:
        import asyncio

        from memtomem.server.context import AppContext
        from memtomem.server.tools.status_config import (
            collect_status_report,
            render_status_report,
        )

        app = AppContext.from_components(_mock_components(config=config))
        data = asyncio.run(collect_status_report(app))
        return data, render_status_report(data)

    def test_openai_cohere_and_remote_llm_are_listed(self) -> None:
        data, text = self._report(
            Mem2MemConfig(
                embedding={"provider": "openai", "model": "text-embedding-3-small"},
                llm={"enabled": True, "provider": "ollama", "base_url": "http://gpu.lan:11434"},
                rerank={"enabled": True, "provider": "cohere"},
            )
        )
        endpoints = data["inference"]["remote_endpoints"]
        assert [(e["component"], e["provider"], e["host"]) for e in endpoints] == [
            ("embedding", "openai", "api.openai.com"),
            ("llm", "ollama", "gpu.lan:11434"),
            ("rerank", "cohere", "api.cohere.ai"),
        ]
        lines = text.splitlines()
        start = lines.index("Remote inference endpoints")
        assert lines[start + 2 : start + 6] == [
            "  - embedding (openai) -> api.openai.com: sends note text and search queries",
            "  - llm (ollama) -> gpu.lan:11434: sends note text, queries and session notes "
            "for the enabled LLM features",
            "  - rerank (cohere) -> api.cohere.ai: sends search queries and the text of "
            "candidate results",
            "  Not covered: Langfuse session tracing, webhooks, and content returned to "
            "the connected MCP client.",
        ]
        assert "LLM:       ollama" in lines
        assert "Reranker:  cohere" in lines

    def test_local_providers_report_none_configured(self) -> None:
        data, text = self._report(
            Mem2MemConfig(
                embedding={"provider": "ollama", "model": "nomic-embed-text"},
                llm={"enabled": True, "provider": "ollama"},
                rerank={"enabled": True, "provider": "fastembed"},
            )
        )
        assert data["inference"]["remote_endpoints"] == []
        lines = text.splitlines()
        start = lines.index("Remote inference endpoints")
        assert lines[start + 2] == "  none configured"

    def test_a_password_that_ends_the_host_early_is_not_shown(self) -> None:
        data, text = self._report(
            Mem2MemConfig(
                embedding={
                    "provider": "openai",
                    "model": "text-embedding-3-small",
                    "base_url": "https://usermark:1234/ss@host.example/v1",
                }
            )
        )
        assert [e["host"] for e in data["inference"]["remote_endpoints"]] == ["an unreadable URL"]
        assert (
            "  - embedding (openai) -> an unreadable URL: sends note text and search queries"
            in text.splitlines()
        )
        assert "usermark" not in text

    def test_malformed_punycode_base_url_does_not_break_the_report(self) -> None:
        data, text = self._report(
            Mem2MemConfig(
                embedding={
                    "provider": "openai",
                    "model": "text-embedding-3-small",
                    "base_url": "https://xn--a.example",
                }
            )
        )
        assert [e["host"] for e in data["inference"]["remote_endpoints"]] == ["xn--a.example"]
        assert (
            "  - embedding (openai) -> xn--a.example: sends note text and search queries"
            in text.splitlines()
        )

    def test_a_base_url_that_cannot_be_read_does_not_break_the_report(self) -> None:
        data, text = self._report(
            Mem2MemConfig(
                embedding={
                    "provider": "openai",
                    "model": "text-embedding-3-small",
                    "base_url": "http://[fe80::1%이더넷]/v1",
                },
                llm={
                    "enabled": True,
                    "provider": "openai",
                    "base_url": "https://h.example/" + "한" * 7400 + "/v1",
                },
            )
        )
        assert [
            (e["component"], e["provider"], e["host"])
            for e in data["inference"]["remote_endpoints"]
        ] == [
            ("embedding", "openai", "an unreadable URL"),
            ("llm", "openai", "an unreadable URL"),
        ]
        lines = text.splitlines()
        assert (
            "  - embedding (openai) -> an unreadable URL: sends note text and search queries"
            in lines
        )
        assert "LLM:       openai" in lines
