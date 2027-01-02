"""Tests for pre-#2762 header-above-heading opt-in migration (#3067)."""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from helpers import set_home
from memtomem import privacy
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.cli import cli
from memtomem.config import IndexingConfig
from memtomem.embedding.noop import NoopEmbedder
from memtomem.errors import TransactionOwnedError
from memtomem.indexing.engine import IndexEngine
from memtomem.tools.header_migration import (
    MIGRATION_IMPACT_NOTE,
    NothingToMigrateError,
    apply_header_migrations,
    detect_header_migrations,
    migrate_headers_in_text,
    preview_header_migrations,
    rewrite_entry_headers,
)
from memtomem.tools.memory_writer import NonLfLineBreakError, SourceReplacedError

T1 = "2026-07-12T03:11:15+00:00"
T2 = "2026-07-12T03:11:21+00:00"
T3 = "2026-07-12T04:00:00+00:00"


@pytest.fixture(autouse=True)
def _reset_privacy():
    privacy.reset_for_tests()
    yield
    privacy.reset_for_tests()


@pytest.fixture
def isolated_cli(bm25_only_components, monkeypatch, tmp_path):
    """Route CLI commands to an isolated HOME and BM25-only components."""
    comp, mem_dir = bm25_only_components
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    set_home(monkeypatch, home)

    config_dir = home / ".memtomem"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(
        json.dumps({"indexing": {"memory_dirs": [str(mem_dir)]}}),
        encoding="utf-8",
    )

    @asynccontextmanager
    async def fake():
        yield comp

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake)
    return comp, mem_dir, home


class TestDetectionAndTextMigration:
    def test_migrates_exact_pre_2762_layout_with_tags(self) -> None:
        text = (
            "## Alpha\n\n"
            f"> created: {T1}\n"
            '> tags: ["alpha"]\n\n'
            "alpha body\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "## Mine\n\n"
            "beta body\n"
        )
        migrated, matches = migrate_headers_in_text(text)

        assert len(matches) == 1
        m = matches[0]
        assert m.heading == "## Mine"
        assert m.created == T2
        assert m.tags == ("beta",)
        assert m.preceding_heading == "## Alpha"
        assert m.has_preceding_content is True

        expected = (
            "## Alpha\n\n"
            f"> created: {T1}\n"
            '> tags: ["alpha"]\n\n'
            "alpha body\n\n"
            "## Mine\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "beta body\n"
        )
        assert migrated == expected

        # Verify MarkdownChunker now assigns tags & created_at to ## Mine, and
        # strips the leaked header from ## Alpha.
        chunks = {
            c.metadata.heading_hierarchy[-1]: c
            for c in MarkdownChunker().chunk_file(Path("/tmp/day.md"), migrated)
        }
        assert chunks["## Alpha"].content == "alpha body"
        assert chunks["## Alpha"].metadata.tags == ("alpha",)
        assert chunks["## Mine"].content == "beta body"
        assert chunks["## Mine"].metadata.tags == ("beta",)
        assert chunks["## Mine"].metadata.entry_created_at == datetime.fromisoformat(T2)

        # Idempotent on second pass.
        second, second_matches = migrate_headers_in_text(migrated)
        assert second == migrated
        assert second_matches == []

    def test_migrates_created_only_header_without_tags(self) -> None:
        text = f"## Alpha\n\nalpha body\n\n> created: {T2}\n\n## Mine\n\nbeta body\n"
        migrated, matches = migrate_headers_in_text(text)
        assert len(matches) == 1
        assert matches[0].tags == ()
        assert migrated == (f"## Alpha\n\nalpha body\n\n## Mine\n\n> created: {T2}\n\nbeta body\n")

    def test_preserves_non_ascii_tags_verbatim(self) -> None:
        text = (
            "## Alpha\n\n"
            "alpha body\n\n"
            f"> created: {T2}\n"
            '> tags: ["결정", "memtomem"]\n\n'
            "## Mine\n\n"
            "beta body\n"
        )
        migrated, matches = migrate_headers_in_text(text)
        assert len(matches) == 1
        assert matches[0].tags == ("결정", "memtomem")
        assert '> tags: ["결정", "memtomem"]' in migrated

    def test_migrates_entry_with_subheadings_and_eof_heading_only(self) -> None:
        text = (
            "## Alpha\n\n"
            "alpha body\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "## Mine\n\n"
            "### Sub\n\n"
            "sub body\n\n"
            f"> created: {T3}\n"
            '> tags: ["gamma"]\n\n'
            "## EmptyEnd\n"
        )
        migrated, matches = migrate_headers_in_text(text)
        assert [m.heading for m in matches] == ["## Mine", "## EmptyEnd"]
        assert migrated == (
            "## Alpha\n\n"
            "alpha body\n\n"
            "## Mine\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "### Sub\n\n"
            "sub body\n\n"
            "## EmptyEnd\n\n"
            f"> created: {T3}\n"
            '> tags: ["gamma"]\n'
        )
        chunks = {
            c.metadata.heading_hierarchy[-1]: c
            for c in MarkdownChunker().chunk_file(Path("/tmp/day.md"), migrated)
        }
        assert chunks["### Sub"].metadata.tags == ("beta",)
        assert chunks["### Sub"].metadata.entry_created_at == datetime.fromisoformat(T2)

    def test_migrates_entry_after_frontmatter_without_preceding_content(self) -> None:
        text = (
            f'---\ntopic: daily\n---\n\n> created: {T2}\n> tags: ["beta"]\n\n## Mine\n\nbeta body\n'
        )
        migrated, matches = migrate_headers_in_text(text)
        assert len(matches) == 1
        assert matches[0].has_preceding_content is False
        assert matches[0].preceding_heading is None
        assert migrated == (
            f'---\ntopic: daily\n---\n\n## Mine\n\n> created: {T2}\n> tags: ["beta"]\n\nbeta body\n'
        )

    @pytest.mark.parametrize(
        "text",
        [
            # Directly under an existing heading (empty ## Alpha).
            f'## Alpha\n\n> created: {T2}\n> tags: ["beta"]\n\n## Mine\n\nbeta body\n',
            # Directly under an h1 or h3 heading.
            f"# Top\n\n> created: {T2}\n\n## Mine\n\nbody\n",
            f"### Sub\n\n> created: {T2}\n\n## Mine\n\nbody\n",
            # Invalid created timestamp or date-only value.
            "body\n\n> created: yesterday\n\n## Mine\n\nbody\n",
            "body\n\n> created: 2026-07-12\n\n## Mine\n\nbody\n",
            # Extra lines in the blockquote group.
            f"body\n\n> created: {T2}\n> note: user quote\n\n## Mine\n\nbody\n",
            f'body\n\n> created: {T2}\n> tags: ["a"]\n> extra\n\n## Mine\n\nbody\n',
            f"body\n\n> user quote\n> created: {T2}\n\n## Mine\n\nbody\n",
            # Lazy continuation tags line without leading '> '.
            f'body\n\ntagless\n\n> created: {T2}\ntags: ["a"]\n\n## Mine\n\nbody\n',
            # Attached directly to prose without blank line.
            f"alpha body\n> created: {T2}\n\n## Mine\n\nbody\n",
            # Non-h2 target heading.
            f'body\n\n> created: {T2}\n> tags: ["a"]\n\n### NotH2\n\nbody\n',
            f'body\n\n> created: {T2}\n> tags: ["a"]\n\n# Top\n\nbody\n',
            # Inside fenced code block.
            f'body\n\n```markdown\n> created: {T2}\n> tags: ["a"]\n\n## Mine\n```\n',
            f"body\n\n~~~\n> created: {T2}\n\n## Mine\n~~~\n",
            # No blank line between header and ## Mine.
            f"body\n\n> created: {T2}\n## Mine\n\nbody\n",
            # ## Mine already has its own > created: directly beneath it.
            f'body\n\n> created: {T2}\n> tags: ["a"]\n\n## Mine\n\n> created: {T3}\n\nbody\n',
        ],
    )
    def test_leaves_non_writer_shapes_and_ambiguous_cases_alone(self, text: str) -> None:
        assert detect_header_migrations(text) == []
        migrated, matches = migrate_headers_in_text(text)
        assert matches == []
        assert migrated == text


class TestPreviewApplyAndInvariants:
    @pytest.mark.asyncio
    async def test_preview_writes_nothing_and_apply_rewrites_and_reindexes(
        self, bm25_only_components
    ) -> None:
        comp, mem_dir = bm25_only_components
        note = mem_dir / "2026-07-12.md"
        original = (
            "## Alpha\n\n"
            f"> created: {T1}\n"
            '> tags: ["alpha"]\n\n'
            "alpha body unique phrase " + ("word " * 140) + "\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "## Mine\n\n"
            "beta body " + ("detail " * 140) + "\n\n"
            "### Sub\n\n"
            "sub body " + ("item " * 240) + "\n"
        )
        note.write_text(original, encoding="utf-8")
        await comp.index_engine.index_file(note)

        before_chunks = {
            c.metadata.heading_hierarchy[-1]: c
            for c in await comp.storage.list_chunks_by_source(note)
        }
        assert "> created:" in before_chunks["## Alpha"].content
        assert before_chunks["## Mine"].metadata.tags == ()
        assert before_chunks["## Mine"].created_at.astimezone(
            timezone.utc
        ) != datetime.fromisoformat(T2)
        assert before_chunks["### Sub"].metadata.tags == ()
        alpha_id_before = before_chunks["## Alpha"].id
        alpha_hash_before = before_chunks["## Alpha"].content_hash

        # Also include an unindexed file to verify entry_created_at on fresh index.
        unindexed = mem_dir / "unindexed.md"
        unindexed.write_text(original, encoding="utf-8")

        # Preview on a third clean unindexed file creates no lock sidecar and changes nothing.
        clean_note = mem_dir / "clean.md"
        clean_note.write_text("## Clean\n\nclean body\n", encoding="utf-8")
        ro_engine = IndexEngine(
            storage=None,
            embedder=NoopEmbedder(),
            config=IndexingConfig(memory_dirs=[mem_dir]),
        )
        before_mtime_ns = note.stat().st_mtime_ns
        preview = preview_header_migrations(ro_engine)
        assert preview.scanned_files == 3
        assert preview.total_entries == 2
        assert not preview.errors
        assert {f.path for f in preview.files} == {note.resolve(), unindexed.resolve()}
        assert note.read_text(encoding="utf-8") == original
        assert note.stat().st_mtime_ns == before_mtime_ns
        assert not (mem_dir / f".{clean_note.name}.lock").exists()

        # Apply: rewrites in place and re-indexes (and still does not lock clean.md).
        report = await apply_header_migrations(comp.index_engine, surface="cli")
        assert report.scanned_files == 3
        assert report.total_entries == 2
        assert not report.errors
        assert len(report.files) == 2
        assert all(r.entries_moved == 1 and r.indexed_chunks >= 1 for r in report.files)
        assert not (mem_dir / f".{clean_note.name}.lock").exists()

        after_chunks = {
            c.metadata.heading_hierarchy[-1]: c
            for c in await comp.storage.list_chunks_by_source(note)
        }
        assert after_chunks["## Alpha"].content.startswith("alpha body unique phrase")
        assert after_chunks["## Alpha"].content_hash != alpha_hash_before
        assert after_chunks["## Alpha"].id != alpha_id_before
        assert after_chunks["## Mine"].metadata.tags == ("beta",)
        assert after_chunks["### Sub"].metadata.tags == ("beta",)

        fresh_chunks = {
            c.metadata.heading_hierarchy[-1]: c
            for c in await comp.storage.list_chunks_by_source(unindexed)
        }
        assert fresh_chunks["## Alpha"].content.startswith("alpha body unique phrase")
        assert fresh_chunks["## Mine"].metadata.tags == ("beta",)
        assert fresh_chunks["## Mine"].created_at.astimezone(
            timezone.utc
        ) == datetime.fromisoformat(T2)
        assert fresh_chunks["### Sub"].metadata.tags == ("beta",)
        assert fresh_chunks["### Sub"].created_at.astimezone(
            timezone.utc
        ) == datetime.fromisoformat(T2)

        # Second run is a clean no-op.
        second = await apply_header_migrations(comp.index_engine, surface="cli")
        assert second.total_entries == 0
        assert second.files == ()
        assert not second.errors

    def test_identity_mismatch_and_nothing_to_migrate_refuse_without_writing(
        self, tmp_path: Path
    ) -> None:
        note = tmp_path / "note.md"
        original = f"alpha\n\n> created: {T2}\n\n## Mine\n\nbeta\n"
        note.write_text(original, encoding="utf-8")
        st = note.stat()
        wrong_identity = (st.st_dev, st.st_ino + 1)

        with pytest.raises(SourceReplacedError):
            rewrite_entry_headers(note, expected_identity=wrong_identity)
        assert note.read_text(encoding="utf-8") == original

        clean = tmp_path / "clean.md"
        clean.write_text("## Clean\n\nbody\n", encoding="utf-8")
        with pytest.raises(NothingToMigrateError):
            rewrite_entry_headers(clean)

    def test_hard_linked_file_and_non_lf_line_break_are_refused(self, tmp_path: Path) -> None:
        if hasattr(os, "link"):
            linked = tmp_path / "linked.md"
            alias = tmp_path / "alias.md"
            content = f"alpha\n\n> created: {T2}\n\n## Mine\n\nbeta\n"
            linked.write_text(content, encoding="utf-8")
            os.link(linked, alias)
            from memtomem.source_provenance import RewriteHardLinkedError

            with pytest.raises(RewriteHardLinkedError):
                rewrite_entry_headers(linked)
            assert linked.read_text(encoding="utf-8") == content

        non_lf = tmp_path / "non_lf.md"
        bad_text = f"alpha\n\n> created: {T2}\n\n## Mine\n\nbeta\u2028line\n"
        non_lf.write_text(bad_text, encoding="utf-8")
        with pytest.raises(NonLfLineBreakError):
            rewrite_entry_headers(non_lf)
        assert non_lf.read_text(encoding="utf-8") == bad_text

    @pytest.mark.asyncio
    async def test_skips_read_only_dirs_and_symlinks_and_rolls_back_on_index_failure(
        self, bm25_only_components, monkeypatch, tmp_path: Path
    ) -> None:
        comp, mem_dir = bm25_only_components
        ro_dir = tmp_path / "ro_mem"
        ro_dir.mkdir()
        ro_note = ro_dir / "ro.md"
        ro_content = f"alpha\n\n> created: {T2}\n\n## Mine\n\nbeta\n"
        ro_note.write_text(ro_content, encoding="utf-8")

        outside = tmp_path / "outside.md"
        outside.write_text(ro_content, encoding="utf-8")
        symlink_note = mem_dir / "sym.md"
        symlink_note.symlink_to(outside)

        cfg = IndexingConfig(memory_dirs=[mem_dir], read_only_memory_dirs=[ro_dir])
        ro_engine = IndexEngine(storage=None, embedder=NoopEmbedder(), config=cfg)
        preview = preview_header_migrations(ro_engine)
        assert preview.files == ()
        assert ro_note.read_text(encoding="utf-8") == ro_content
        assert outside.read_text(encoding="utf-8") == ro_content

        # Real writable note whose index_file fails -> pre-image is restored.
        rw_note = mem_dir / "rw.md"
        rw_note.write_text(ro_content, encoding="utf-8")

        async def boom(*_args, **_kwargs):
            raise RuntimeError("index exploded")

        monkeypatch.setattr(comp.index_engine, "index_file", boom)
        with pytest.raises(RuntimeError, match="index exploded"):
            await apply_header_migrations(comp.index_engine, surface="cli")
        assert rw_note.read_text(encoding="utf-8") == ro_content


async def test_a_busy_writer_is_one_files_error(bm25_only_components) -> None:
    """The batch goes on, and the error says what the file holds now (#4648)."""
    comp, mem_dir = bm25_only_components
    original = f"alpha\n\n> created: {T2}\n\n## Mine\n\nbeta\n"
    busy, fine = mem_dir / "a.md", mem_dir / "b.md"
    for note in (busy, fine):
        note.write_text(original, encoding="utf-8")
    index, held = comp.index_engine.index_file, True

    async def index_file(path, *args, **kwargs):
        nonlocal held
        if Path(path).name == busy.name and held:
            held = False
            raise TransactionOwnedError("busy")
        return await index(path, *args, **kwargs)

    comp.index_engine.index_file = index_file

    report = await apply_header_migrations(comp.index_engine, surface="cli")

    assert [r.path.name for r in report.files] == [fine.name]
    (error,) = report.errors
    assert error.path.name == busy.name
    assert "the change was rolled back" in error.error
    assert busy.read_text(encoding="utf-8") == original


class TestMigrateHeadersCLI:
    def test_preview_and_apply_cli_and_shared_memory_alias(self, isolated_cli) -> None:
        comp, mem_dir, _home = isolated_cli
        note = mem_dir / "2026-07-12.md"
        original = (
            "## Alpha\n\n"
            f"> created: {T1}\n"
            '> tags: ["alpha"]\n\n'
            "alpha body\n\n"
            f"> created: {T2}\n"
            '> tags: ["beta"]\n\n'
            "## Mine\n\n"
            "beta body\n"
        )
        note.write_text(original, encoding="utf-8")

        runner = CliRunner()

        # Preview via `mm mem migrate-headers`
        preview_res = runner.invoke(cli, ["mem", "migrate-headers"])
        assert preview_res.exit_code == 0, preview_res.output
        assert "2026-07-12.md" in preview_res.output
        assert "## Mine" in preview_res.output
        assert MIGRATION_IMPACT_NOTE in preview_res.output
        assert "Preview only" in preview_res.output
        assert note.read_text(encoding="utf-8") == original

        # Preview JSON via `mm memory migrate-headers --json`
        json_preview = runner.invoke(cli, ["memory", "migrate-headers", "--json"])
        assert json_preview.exit_code == 0, json_preview.output
        preview_data = json.loads(json_preview.stdout)
        assert preview_data["applied"] is False
        assert preview_data["total_entries"] == 1
        assert preview_data["files"][0]["entries"][0]["changes_previous_chunk"] is True
        assert preview_data["impact"] == MIGRATION_IMPACT_NOTE

        # Apply via `mm mem migrate-headers --apply --json`
        apply_res = runner.invoke(cli, ["mem", "migrate-headers", "--apply", "--json"])
        assert apply_res.exit_code == 0, apply_res.output
        apply_data = json.loads(apply_res.stdout)
        assert apply_data["ok"] is True
        assert apply_data["applied"] is True
        assert apply_data["total_entries"] == 1
        assert apply_data["files"][0]["indexed_chunks"] >= 1

        assert "> created: " + T2 in note.read_text(encoding="utf-8")
        # Clean second run
        clean_res = runner.invoke(cli, ["mem", "migrate-headers"])
        assert clean_res.exit_code == 0
        assert "0 entries to migrate" in clean_res.output

    def test_cli_json_error_on_missing_or_unmanaged_path(
        self, isolated_cli, tmp_path: Path
    ) -> None:
        runner = CliRunner()
        missing = tmp_path / "does-not-exist.md"
        res = runner.invoke(cli, ["mem", "migrate-headers", str(missing), "--json"])
        assert res.exit_code != 0
        payload = json.loads(res.stdout)
        assert "error" in payload

        unmanaged = tmp_path / "outside.md"
        unmanaged.write_text("hi\n", encoding="utf-8")
        res2 = runner.invoke(cli, ["mem", "migrate-headers", str(unmanaged), "--apply", "--json"])
        assert res2.exit_code != 0
        payload2 = json.loads(res2.output if not res2.stdout else res2.stdout)
        assert payload2["ok"] is False
        assert "reason" in payload2

    @pytest.mark.asyncio
    async def test_single_file_target_and_privacy_preflight_refusal(
        self, bm25_only_components, tmp_path: Path
    ) -> None:
        comp, mem_dir = bm25_only_components
        clean = mem_dir / "other.md"
        clean.write_text(f"alpha\n\n> created: {T2}\n\n## Other\n\nbeta\n", encoding="utf-8")

        secret_note = mem_dir / "secret.md"
        fake_key = "AKIA" + "IOSFODNN7EXAMPLE"
        secret_content = (
            f'alpha\n\n> created: {T2}\n> tags: ["sec"]\n\n## SecretEntry\n\naws {fake_key}\n'
        )
        secret_note.write_text(secret_content, encoding="utf-8")

        report = await apply_header_migrations(
            comp.index_engine, target_path=secret_note, surface="cli"
        )
        assert report.scanned_files == 1
        assert report.files == ()
        assert len(report.errors) == 1
        assert report.errors[0].path == secret_note.resolve()
        # Untouched on refusal, and sibling file was out of scope.
        assert secret_note.read_text(encoding="utf-8") == secret_content
        assert (
            clean.read_text(encoding="utf-8") == f"alpha\n\n> created: {T2}\n\n## Other\n\nbeta\n"
        )
