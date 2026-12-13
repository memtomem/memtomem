"""Regression tests for issue #3301: bundle import respects indexer exclude rules.

Verifies that ``import_chunks`` (and its MCP ``mem_import`` and Web
``POST /export/import`` surfaces) skips records whose destination
``source_file`` is excluded by the built-in secret/noise denylist,
``indexing.exclude_patterns``, provider index-file conventions, or nested
worktree rules — matching ``IndexEngine.is_excluded`` / ``index_file`` and
``mm purge --matching-excluded``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from memtomem.cli.purge_cmd import find_sources_matching_excluded
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.tools.export_import import export_chunks, import_chunks

_CLEAN_EXCLUDED_TEXT = "Benign content stored under an excluded path before the rule applied."
_CLEAN_NORMAL_TEXT = "Ordinary public note that should restore and remain searchable."


def _foreign_bundle(path: Path, records: list[dict], relations: list[dict] | None = None) -> Path:
    payload = {
        "version": "4",
        "format": "memtomem-memory-bundle",
        "exported_at": "2026-11-12T00:00:00+00:00",
        "total_chunks": len(records),
        "chunks": records,
        "relations": relations or [],
        "provenance": None,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _v4_record(
    content: str,
    *,
    source_file: Path,
    scope: str = "user",
    project_root: Path | None = None,
) -> dict:
    return {
        "chunk_id": str(uuid4()),
        "content_hash": "",
        "content": content,
        "source_file": str(source_file),
        "heading_hierarchy": [],
        "retrieval_context": "",
        "redaction_count": 0,
        "source_read_only": False,
        "chunk_type": "raw_text",
        "start_line": 1,
        "end_line": 1,
        "language": "en",
        "tags": [],
        "namespace": "default",
        "created_at": "2026-11-12T00:00:00+00:00",
        "updated_at": "2026-11-12T00:00:00+00:00",
        "scope": scope,
        "project_root": str(project_root) if project_root is not None else None,
        "valid_from_unix": None,
        "valid_to_unix": None,
        "overlap_before": 0,
        "overlap_after": 0,
    }


async def _seed_chunk(
    comp,
    *,
    source_file: Path,
    content: str,
    scope: str = "user",
    project_root: Path | None = None,
) -> Chunk:
    chunk = Chunk(
        content=content,
        metadata=ChunkMetadata(
            source_file=source_file,
            heading_hierarchy=(),
            chunk_type=ChunkType.RAW_TEXT,
            start_line=1,
            end_line=1,
            scope=scope,
            project_root=project_root,
        ),
        embedding=[0.0] * comp.config.embedding.dimension,
    )
    await comp.storage.upsert_chunks([chunk])
    return chunk


async def _search_hits(comp, query: str) -> list[str]:
    results, _ = await comp.search_pipeline.search(query, top_k=20)
    return [r.chunk.content for r in results]


class TestBuiltinExcludeDenylist:
    @pytest.mark.asyncio
    async def test_self_export_and_foreign_bundle_skip_builtin_excluded_path(
        self, bm25_only_components, tmp_path
    ):
        comp, mem_dir = bm25_only_components
        creds_path = (mem_dir / "oauth_creds.json").resolve()
        creds_path.write_text(_CLEAN_EXCLUDED_TEXT, encoding="utf-8")

        assert comp.index_engine.is_excluded(creds_path)
        idx_stats = await comp.index_engine.index_file(creds_path)
        assert idx_stats.indexed_chunks == 0

        # Simulate a legacy/pre-denylist stored row, export, then purge it.
        await _seed_chunk(comp, source_file=creds_path, content=_CLEAN_EXCLUDED_TEXT)
        bundle_path = tmp_path / "self-backup.json"
        await export_chunks(comp.storage, output_path=bundle_path)
        matched = find_sources_matching_excluded(
            await comp.storage.get_all_source_files(),
            comp.config.indexing.exclude_patterns,
            comp.config.indexing.all_index_roots(),
        )
        assert matched == [creds_path]
        for sf in matched:
            await comp.storage.delete_by_source(sf)
        assert await comp.storage.recall_chunks(limit=20) == []

        # Self-export re-import must skip oauth_creds.json (with or without indexing_config).
        stats = await import_chunks(
            comp.storage,
            comp.embedder,
            bundle_path,
            indexing_config=comp.config.indexing,
        )
        assert stats.total_chunks == 1
        assert stats.imported_chunks == 0
        assert stats.excluded_chunks == 1
        assert "excluded_source_files" in stats.warnings
        assert await comp.storage.recall_chunks(limit=20) == []
        assert await _search_hits(comp, "excluded path") == []

        # Built-in denylist also applies when indexing_config is omitted.
        stats_default = await import_chunks(comp.storage, comp.embedder, bundle_path)
        assert stats_default.imported_chunks == 0
        assert stats_default.excluded_chunks == 1
        assert await comp.storage.recall_chunks(limit=20) == []

        # Unsigned foreign bundle is skipped identically.
        foreign_path = _foreign_bundle(
            tmp_path / "foreign.json",
            [_v4_record(_CLEAN_EXCLUDED_TEXT, source_file=creds_path)],
        )
        stats_foreign = await import_chunks(
            comp.storage,
            comp.embedder,
            foreign_path,
            indexing_config=comp.config.indexing,
        )
        assert stats_foreign.imported_chunks == 0
        assert stats_foreign.excluded_chunks == 1
        assert "excluded_source_files" in stats_foreign.warnings
        assert await _search_hits(comp, "excluded path") == []


class TestUserExcludePatterns:
    @pytest.mark.asyncio
    async def test_mixed_bundle_skips_excluded_and_imports_normal(
        self, bm25_only_components, tmp_path
    ):
        comp, mem_dir = bm25_only_components
        private_dir = mem_dir / "secret_notes"
        public_dir = mem_dir / "public"
        private_dir.mkdir()
        public_dir.mkdir()
        private_file = (private_dir / "plan.md").resolve()
        public_file = (public_dir / "note.md").resolve()
        private_file.write_text(_CLEAN_EXCLUDED_TEXT, encoding="utf-8")
        public_file.write_text(_CLEAN_NORMAL_TEXT, encoding="utf-8")

        # Export before the exclude pattern was configured.
        c_priv = await _seed_chunk(comp, source_file=private_file, content=_CLEAN_EXCLUDED_TEXT)
        c_pub = await _seed_chunk(comp, source_file=public_file, content=_CLEAN_NORMAL_TEXT)
        bundle_path = tmp_path / "backup.json"
        await export_chunks(comp.storage, output_path=bundle_path)

        # Add exclude pattern and purge matching rows (the issue #3301 repro).
        comp.config.indexing.exclude_patterns = ["**/secret_notes/**"]
        assert comp.index_engine.is_excluded(private_file)
        assert not comp.index_engine.is_excluded(public_file)

        matched = find_sources_matching_excluded(
            await comp.storage.get_all_source_files(),
            comp.config.indexing.exclude_patterns,
            comp.config.indexing.all_index_roots(),
        )
        assert matched == [private_file]
        for sf in [*matched, public_file]:
            await comp.storage.delete_by_source(sf)

        # Restoring the self-export skips secret_notes/plan.md and restores public/note.md.
        stats = await import_chunks(
            comp.storage,
            comp.embedder,
            bundle_path,
            indexing_config=comp.config.indexing,
        )
        assert stats.total_chunks == 2
        assert stats.imported_chunks == 1
        assert stats.excluded_chunks == 1
        assert "excluded_source_files" in stats.warnings
        stored = await comp.storage.recall_chunks(limit=20)
        assert [c.content for c in stored] == [_CLEAN_NORMAL_TEXT]
        assert await _search_hits(comp, "excluded path") == []
        assert await _search_hits(comp, "public note") == [_CLEAN_NORMAL_TEXT]

        # Foreign bundle with a relation linking the excluded and normal chunks drops the edge.
        await comp.storage.delete_by_source(public_file)
        r_priv = _v4_record(_CLEAN_EXCLUDED_TEXT, source_file=private_file)
        r_pub = _v4_record(_CLEAN_NORMAL_TEXT, source_file=public_file)
        foreign_path = _foreign_bundle(
            tmp_path / "foreign-mixed.json",
            [r_priv, r_pub],
            [
                {
                    "source_id": r_priv["chunk_id"],
                    "target_id": r_pub["chunk_id"],
                    "relation_type": "related",
                }
            ],
        )
        stats_foreign = await import_chunks(
            comp.storage,
            comp.embedder,
            foreign_path,
            indexing_config=comp.config.indexing,
        )
        assert stats_foreign.total_chunks == 2
        assert stats_foreign.imported_chunks == 1
        assert stats_foreign.excluded_chunks == 1
        assert stats_foreign.restored_relations == 0
        assert stats_foreign.skipped_relations == 1
        assert [c.content for c in await comp.storage.recall_chunks(limit=20)] == [
            _CLEAN_NORMAL_TEXT
        ]
        assert c_priv.id != c_pub.id

    @pytest.mark.asyncio
    async def test_provider_index_file_convention_is_excluded(self, bm25_only_components, tmp_path):
        comp, _ = bm25_only_components
        claude_mem_dir = (tmp_path / ".claude" / "projects" / "demo" / "memory").resolve()
        claude_mem_dir.mkdir(parents=True)
        index_md = (claude_mem_dir / "MEMORY.md").resolve()
        topic_md = (claude_mem_dir / "feedback.md").resolve()
        index_md.write_text("# Index\n", encoding="utf-8")
        topic_md.write_text("Actual memory content.\n", encoding="utf-8")

        comp.config.indexing.memory_dirs.append(claude_mem_dir)
        assert comp.index_engine.is_excluded(index_md)
        assert not comp.index_engine.is_excluded(topic_md)

        bundle = _foreign_bundle(
            tmp_path / "claude.json",
            [
                _v4_record("Index file entry", source_file=index_md),
                _v4_record("Topic file entry", source_file=topic_md),
            ],
        )
        stats = await import_chunks(
            comp.storage,
            comp.embedder,
            bundle,
            indexing_config=comp.config.indexing,
        )
        assert stats.total_chunks == 2
        assert stats.imported_chunks == 1
        assert stats.excluded_chunks == 1
        stored = await comp.storage.recall_chunks(limit=20)
        assert [c.content for c in stored] == ["Topic file entry"]

    @pytest.mark.asyncio
    async def test_project_root_map_and_on_conflict_update_skip_excluded(
        self, bm25_only_components, tmp_path
    ):
        comp, _ = bm25_only_components
        new_proj = (tmp_path / "new-proj").resolve()
        new_proj_mem = new_proj / ".memtomem" / "memories.local"
        (new_proj_mem / "secret_notes").mkdir(parents=True)
        comp.config.indexing.project_memory_dirs.append(new_proj_mem)
        comp.config.indexing.exclude_patterns = ["**/secret_notes/**"]

        old_proj = tmp_path / "old-proj"  # never created; absolute on every OS
        old_file = old_proj / ".memtomem" / "memories.local" / "secret_notes" / "plan.md"
        mapped_file = (new_proj_mem / "secret_notes" / "plan.md").resolve()

        # Pre-seed an existing row at the mapped excluded path with matching content.
        existing = await _seed_chunk(
            comp,
            source_file=mapped_file,
            content=_CLEAN_EXCLUDED_TEXT,
            scope="project_local",
            project_root=new_proj,
        )
        rec = _v4_record(
            _CLEAN_EXCLUDED_TEXT,
            source_file=old_file,
            scope="project_local",
            project_root=old_proj,
        )
        rec["tags"] = ["should-not-update"]
        bundle = _foreign_bundle(tmp_path / "proj.json", [rec])

        stats = await import_chunks(
            comp.storage,
            comp.embedder,
            bundle,
            on_conflict="update",
            indexing_config=comp.config.indexing,
            project_root_map={str(old_proj): str(new_proj)},
        )
        assert stats.excluded_chunks == 1
        assert stats.updated_chunks == 0
        assert stats.imported_chunks == 0
        reloaded = await comp.storage.get_chunks_batch([existing.id])
        assert reloaded[existing.id].metadata.tags == ()

    @pytest.mark.asyncio
    async def test_relative_source_with_path_base_and_root_relative_exclude_pattern(
        self, bm25_only_components, tmp_path
    ):
        comp, mem_dir = bm25_only_components
        comp.config.indexing.exclude_patterns = ["secret_notes/**"]
        rel_excluded = _v4_record(_CLEAN_EXCLUDED_TEXT, source_file=Path("secret_notes/plan.md"))
        rel_normal = _v4_record(_CLEAN_NORMAL_TEXT, source_file=Path("public/note.md"))
        bundle = _foreign_bundle(tmp_path / "rel.json", [rel_excluded, rel_normal])

        stats = await import_chunks(
            comp.storage,
            comp.embedder,
            bundle,
            indexing_config=comp.config.indexing,
            path_base=mem_dir,
        )
        assert stats.total_chunks == 2
        assert stats.imported_chunks == 1
        assert stats.excluded_chunks == 1
        stored = await comp.storage.recall_chunks(limit=20)
        assert [c.content for c in stored] == [_CLEAN_NORMAL_TEXT]


class TestImportSurfacesAndFailClosed:
    @pytest.mark.asyncio
    async def test_mem_import_reports_excluded_without_flagging_untracked_write(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        import memtomem.server.tools.export_import as mcp_ei

        comp, mem_dir = bm25_only_components
        comp.config.indexing.exclude_patterns = ["**/secret_notes/**"]
        private_file = (mem_dir / "secret_notes" / "plan.md").resolve()
        bundle = _foreign_bundle(
            tmp_path / "mcp.json",
            [_v4_record(_CLEAN_EXCLUDED_TEXT, source_file=private_file)],
        )

        flagged: list[str] = []

        async def _fake_flag(app, sid):
            flagged.append(sid or "none")

        app = SimpleNamespace(
            storage=comp.storage,
            embedder=comp.embedder,
            config=comp.config,
            _session_lock=asyncio.Lock(),
            _ending_session_ids=set(),
            current_session_id=None,
            client_cwd=None,
        )

        async def _fake_get_app(ctx):
            return app

        monkeypatch.setattr(mcp_ei, "_get_app_initialized", _fake_get_app)
        monkeypatch.setattr(mcp_ei, "flag_untracked_write", _fake_flag)

        msg = await mcp_ei.mem_import(input_file=str(bundle))
        assert "Excluded skipped: 1" in msg
        assert "excluded_source_files" in msg
        assert flagged == []
        assert await comp.storage.recall_chunks(limit=20) == []

    @pytest.mark.asyncio
    async def test_web_import_skips_excluded_and_reports_count(
        self, bm25_only_components, tmp_path
    ):
        from fastapi import FastAPI

        from memtomem.web.deps import get_config, get_embedder, get_storage
        from memtomem.web.routes import export as web_export

        comp, mem_dir = bm25_only_components
        comp.config.indexing.exclude_patterns = ["**/secret_notes/**"]
        private_file = (mem_dir / "secret_notes" / "plan.md").resolve()
        public_file = (mem_dir / "public.md").resolve()

        app = FastAPI()
        app.include_router(web_export.router)
        app.dependency_overrides[get_storage] = lambda: comp.storage
        app.dependency_overrides[get_embedder] = lambda: comp.embedder
        app.dependency_overrides[get_config] = lambda: comp.config

        payload = json.dumps(
            {
                "version": "4",
                "format": "memtomem-memory-bundle",
                "exported_at": "2026-11-12T00:00:00+00:00",
                "total_chunks": 2,
                "chunks": [
                    _v4_record(_CLEAN_EXCLUDED_TEXT, source_file=private_file),
                    _v4_record(_CLEAN_NORMAL_TEXT, source_file=public_file),
                ],
                "relations": [],
                "provenance": None,
            }
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post(
                "/export/import",
                files={"file": ("bundle.json", payload, "application/json")},
            )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["total_chunks"] == 2
        assert body["imported_chunks"] == 1
        assert body["excluded_chunks"] == 1
        assert "excluded_source_files" in body["warnings"]
        stored = await comp.storage.recall_chunks(limit=20)
        assert [c.content for c in stored] == [_CLEAN_NORMAL_TEXT]

    @pytest.mark.asyncio
    async def test_exclude_check_failure_fails_closed(
        self, bm25_only_components, tmp_path, monkeypatch
    ):
        comp, mem_dir = bm25_only_components
        public_file = (mem_dir / "public.md").resolve()
        bundle = _foreign_bundle(
            tmp_path / "fail.json",
            [_v4_record(_CLEAN_NORMAL_TEXT, source_file=public_file)],
        )

        def _boom(*_args, **_kwargs):
            raise PermissionError("unreadable configured root")

        monkeypatch.setattr("memtomem.indexing.engine._path_is_excluded", _boom)

        with pytest.raises(ValueError, match="exclude rules"):
            await import_chunks(
                comp.storage,
                comp.embedder,
                bundle,
                indexing_config=comp.config.indexing,
            )
        assert await comp.storage.recall_chunks(limit=20) == []
