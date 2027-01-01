"""Tests for retrieval profile / corpus / index fingerprints (#1802, PR-3).

The contract these pin: every fingerprinted dependency registers as drift when
it changes, secrets never enter the profile fingerprint, and configuration knobs
that do not affect ranking (cache TTL) do not perturb it.
"""

from __future__ import annotations

import json

import pytest

from memtomem.config import Mem2MemConfig
from memtomem.quality.fingerprints import (
    case_set_fingerprint,
    corpus_fingerprint,
    index_fingerprint,
    profile_fingerprint,
)
from memtomem.secret_masking import is_secret_key

# (content_hash, heading_hierarchy, namespace, scope, created_at, updated_at,
#  valid_from_unix, valid_to_unix, importance_score, tags, source_file, start_line,
#  project_root, chunk_type, language, end_line, overlap_before, overlap_after,
#  open_code_fence, retrieval_context)
_BASE_CORPUS = [
    (
        "hash-1",
        "[]",
        "default",
        "user",
        "2026-01-01",
        "2026-01-01",
        None,
        None,
        0.0,
        "[]",
        "/n/a.md",
        0,
        None,
        "markdown_section",
        "en",
        3,
        0,
        0,
        "",
        "",
    ),
    (
        "hash-2",
        '["H"]',
        "default",
        "project_shared",
        "2026-01-01",
        "2026-01-02",
        None,
        None,
        0.5,
        '["x"]',
        "/n/b.md",
        4,
        "/proj/one",
        "markdown_section",
        "en",
        10,
        0,
        0,
        "",
        "",
    ),
]

_EMB = {
    "provider": "onnx",
    "model": "m",
    "dimension": 8,
    "policy_fingerprint": "onnx:v1",
    "max_sequence_tokens": 512,
}
# (content_hash, namespace, source_file, start_line, embedding_blob) — durable identity,
# no rowid/uuid.
_VECTORS = [
    ("hash-1", "default", "/n/a.md", 0, b"\x00\x01\x02\x03"),
    ("hash-2", "default", "/n/b.md", 4, b"\x04\x05\x06\x07"),
]
# (content_hash, namespace, source_file, start_line, fts_content, fts_source)
_FTS = [
    ("hash-1", "default", "/n/a.md", 0, "alpha body", "a"),
    ("hash-2", "default", "/n/b.md", 4, "beta body", "b"),
]


def _mutate(rows, index, field, value):
    """Return a copy of a row list with one field of one row changed."""
    out = [list(r) for r in rows]
    out[index][field] = value
    return [tuple(r) for r in out]


class TestProfileFingerprint:
    def test_secrets_never_enter_the_dict(self):
        cfg = Mem2MemConfig()
        cfg.embedding.api_key = "SENTINEL-EMB"
        cfg.rerank.api_key = "SENTINEL-RERANK"
        cfg.llm.api_key = "SENTINEL-LLM"
        cfg.query_expansion.strategy = "llm"  # force the LLM branch to run
        _, knobs = profile_fingerprint(cfg)

        blob = json.dumps(knobs)
        assert "SENTINEL" not in blob

        def _walk(node):
            if isinstance(node, dict):
                for key, child in node.items():
                    assert not is_secret_key(str(key)), f"secret key {key!r} leaked into profile"
                    _walk(child)
            elif isinstance(node, list):
                for child in node:
                    _walk(child)

        _walk(knobs)

    def test_cache_ttl_does_not_change_fingerprint(self):
        cfg = Mem2MemConfig()
        base, _ = profile_fingerprint(cfg)
        cfg.search.cache_ttl = cfg.search.cache_ttl + 999
        after, _ = profile_fingerprint(cfg)
        assert base == after

    def test_ranking_knob_changes_fingerprint(self):
        cfg = Mem2MemConfig()
        base, _ = profile_fingerprint(cfg)
        cfg.decay.enabled = not cfg.decay.enabled
        assert profile_fingerprint(cfg)[0] != base

    def test_llm_identity_only_folded_when_expanding_with_llm(self):
        cfg = Mem2MemConfig()
        cfg.query_expansion.enabled = True
        cfg.query_expansion.strategy = "tags"
        base, knobs = profile_fingerprint(cfg)
        assert "llm" not in knobs["query_expansion"]
        cfg.llm.model = "some-model"
        assert profile_fingerprint(cfg)[0] == base  # LLM identity ignored under tags
        cfg.query_expansion.strategy = "llm"
        assert profile_fingerprint(cfg)[0] != base

    def test_disabled_stage_params_do_not_affect_fingerprint(self):
        # A disabled ranking stage must not drift on its dead parameters —
        # otherwise two ranking-identical profiles compare as incompatible.
        cfg = Mem2MemConfig()
        assert cfg.rerank.enabled is False
        base, knobs = profile_fingerprint(cfg)
        assert set(knobs["rerank"]) == {"enabled"}  # no model/provider when off
        cfg.rerank.model = "some/other-model"
        cfg.rerank.oversample = cfg.rerank.oversample + 5
        assert profile_fingerprint(cfg)[0] == base  # dead params ignored
        cfg.rerank.enabled = True
        assert profile_fingerprint(cfg)[0] != base  # enabling is drift

    def test_mmr_inactive_without_dense(self):
        # MMR is skipped when dense retrieval is off, so lambda_param is dead
        # regardless of mmr.enabled — it must not perturb the fingerprint.
        cfg = Mem2MemConfig()
        cfg.mmr.enabled = True
        cfg.search.enable_dense = False
        base, knobs = profile_fingerprint(cfg)
        assert set(knobs["mmr"]) == {"enabled"}  # inactive → no lambda_param
        cfg.mmr.lambda_param = 0.1
        assert profile_fingerprint(cfg)[0] == base
        # With dense on, MMR is live and lambda_param matters again.
        cfg.search.enable_dense = True
        live, _ = profile_fingerprint(cfg)
        cfg.mmr.lambda_param = 0.9
        assert profile_fingerprint(cfg)[0] != live

    def test_disabled_query_expansion_ignores_strategy(self):
        cfg = Mem2MemConfig()
        assert cfg.query_expansion.enabled is False
        base, _ = profile_fingerprint(cfg)
        cfg.query_expansion.strategy = "llm"
        cfg.llm.model = "x"
        assert profile_fingerprint(cfg)[0] == base  # strategy/LLM dead while off


class TestCorpusFingerprint:
    def test_stable_across_reads(self):
        assert corpus_fingerprint(_BASE_CORPUS) == corpus_fingerprint(list(_BASE_CORPUS))

    def test_order_independent(self):
        assert corpus_fingerprint(_BASE_CORPUS) == corpus_fingerprint(list(reversed(_BASE_CORPUS)))

    @pytest.mark.parametrize(
        "field,value",
        [
            (0, "hash-CHANGED"),  # content edit → content_hash
            (1, '["different heading"]'),  # heading changes retrieval text
            (2, "other-ns"),  # namespace
            (3, "project_local"),  # scope
            (5, "2026-09-09"),  # updated_at (decay ages from it)
            (6, 1234567),  # valid_from_unix
            (8, 0.99),  # importance
            (9, '["newtag"]'),  # tags
            (10, "/n/moved.md"),  # source move (same basename would still differ by full path)
            (11, 99),  # start_line
            (12, "/proj/two"),  # project_root (project-tier retrievability)
            (13, "python_function"),  # chunk_type (filter / code decay / symbol boost)
            (14, "python"),  # language (filter)
            (15, 42),  # end_line (cited line-range pin span)
            (16, 24),  # overlap_before (borrowed prefix exclusion)
            (17, 18),  # overlap_after (borrowed suffix exclusion)
            (18, "````python"),  # open_code_fence (Markdown fence continuation)
            (19, "Symbols: run_task"),  # retrieval_context (merged code symbols)
        ],
    )
    def test_each_dependency_registers_as_drift(self, field, value):
        mutated = _mutate(_BASE_CORPUS, 1, field, value)
        assert corpus_fingerprint(mutated) != corpus_fingerprint(_BASE_CORPUS)

    def test_same_basename_move_still_drifts(self):
        # Two files with the same basename but different directories must not
        # collide — full normalized path feeds the identity hash.
        moved = _mutate(_BASE_CORPUS, 0, 10, "/other/a.md")  # basename a.md unchanged
        assert corpus_fingerprint(moved) != corpus_fingerprint(_BASE_CORPUS)

    def test_multiplicity_preserved(self):
        dup = list(_BASE_CORPUS) + [_BASE_CORPUS[0]]
        assert corpus_fingerprint(dup) != corpus_fingerprint(_BASE_CORPUS)

    def test_language_folding_matches_sqlite_nocase_and_preserves_whitespace(self):
        # SQLite COLLATE NOCASE folds ASCII A-Z -> a-z, preserves surrounding
        # whitespace, and does not fold non-ASCII letters.
        py_lower = _mutate(_BASE_CORPUS, 0, 14, "python")
        py_upper = _mutate(_BASE_CORPUS, 0, 14, "PYTHON")
        py_padded = _mutate(_BASE_CORPUS, 0, 14, " python ")
        non_ascii_upper = _mutate(_BASE_CORPUS, 0, 14, "Éclair")
        non_ascii_lower = _mutate(_BASE_CORPUS, 0, 14, "éclair")

        assert corpus_fingerprint(py_lower) == corpus_fingerprint(py_upper)
        assert corpus_fingerprint(py_lower) != corpus_fingerprint(py_padded)
        assert corpus_fingerprint(non_ascii_upper) != corpus_fingerprint(non_ascii_lower)

    def test_malformed_overlap_and_end_line_metadata_never_raise(self):
        # _strip_row_overlap treats non-int, bool, and <=0 overlap values as 0;
        # corpus_fingerprint and index_fingerprint normalize them identically
        # without raising ValueError, while malformed end_line text still hashes
        # deterministically.
        for bad_overlap in ("bad", -4, True, 3.5, None):
            bad_ob = _mutate(_BASE_CORPUS, 0, 16, bad_overlap)
            bad_oa = _mutate(_BASE_CORPUS, 0, 17, bad_overlap)
            assert corpus_fingerprint(bad_ob) == corpus_fingerprint(_BASE_CORPUS)
            assert corpus_fingerprint(bad_oa) == corpus_fingerprint(_BASE_CORPUS)
            assert index_fingerprint(bad_ob, _VECTORS, _FTS, _EMB) == index_fingerprint(
                _BASE_CORPUS, _VECTORS, _FTS, _EMB
            )

        bad_end = _mutate(_BASE_CORPUS, 0, 15, "bad")
        fp_bad_end = corpus_fingerprint(bad_end)
        assert isinstance(fp_bad_end, str)
        assert fp_bad_end != corpus_fingerprint(_BASE_CORPUS)


class TestIndexFingerprint:
    def _base(self, **kw):
        return index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, _EMB, **kw)

    def test_stable_across_reads(self):
        assert self._base() == self._base()

    def test_vector_blob_edit_drifts(self):
        edited = [("hash-1", "default", "/n/a.md", 0, b"\xff\xff\xff\xff"), _VECTORS[1]]
        assert index_fingerprint(_BASE_CORPUS, edited, _FTS, _EMB) != self._base()

    def test_vector_detaching_from_content_drifts(self):
        # The blobs swap while the content identities stay put — each chunk now
        # points at the other's vector. That is genuine drift.
        swapped = [
            ("hash-1", "default", "/n/a.md", 0, b"\x04\x05\x06\x07"),
            ("hash-2", "default", "/n/b.md", 4, b"\x00\x01\x02\x03"),
        ]
        assert index_fingerprint(_BASE_CORPUS, swapped, _FTS, _EMB) != self._base()

    def test_rekeyed_rebuild_is_stable(self):
        # Same content + same vectors, read back in a different physical order
        # (as a rebuild with new rowids/uuids would produce): NOT drift, because
        # identity is content-based, not rowid/uuid-based.
        reordered = list(reversed(_VECTORS))
        assert index_fingerprint(_BASE_CORPUS, reordered, _FTS, _EMB) == self._base()

    def test_fts_text_edit_drifts(self):
        edited = [("hash-1", "default", "/n/a.md", 0, "ALPHA CHANGED", "a"), _FTS[1]]
        assert index_fingerprint(_BASE_CORPUS, _VECTORS, edited, _EMB) != self._base()

    def test_fts_source_text_edit_drifts(self):
        """The indexed path text is a BM25 input of its own (#3208).

        A store whose rows still hold full paths retrieves differently from one
        holding file names, with the same chunks and content.
        """
        edited = [("hash-1", "default", "/n/a.md", 0, "alpha body", "/n/a.md"), _FTS[1]]
        assert index_fingerprint(_BASE_CORPUS, _VECTORS, edited, _EMB) != self._base()

    def test_embedding_identity_drifts(self):
        other = {**_EMB, "model": "different-model"}
        assert index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, other) != self._base()

    def test_links_only_count_when_provided(self):
        # Endpoints are durable identities: (src content_hash, ns, src, line,
        # tgt content_hash, ns, src, line, link_type, namespace_target).
        links = [
            ("hash-1", "default", "/n/a.md", 0, "hash-2", "default", "/n/b.md", 4, "s", "default")
        ]
        assert self._base(link_rows=links) != self._base()
        assert self._base(link_rows=links) == self._base(link_rows=links)

    def test_link_edit_drifts(self):
        a = self._base(
            link_rows=[
                (
                    "hash-1",
                    "default",
                    "/n/a.md",
                    0,
                    "hash-2",
                    "default",
                    "/n/b.md",
                    4,
                    "s",
                    "default",
                )
            ]
        )
        b = self._base(
            link_rows=[
                (
                    "hash-1",
                    "default",
                    "/n/a.md",
                    0,
                    "hash-3",
                    "default",
                    "/n/c.md",
                    9,
                    "s",
                    "default",
                )
            ]
        )
        assert a != b

    def test_null_source_link_does_not_crash(self):
        # source_id is nullable (ON DELETE SET NULL) → source identity columns
        # arrive as None; the sort must tolerate them.
        self._base(
            link_rows=[(None, None, None, None, "hash-2", "default", "/n/b.md", 4, "s", "default")]
        )

    def test_access_only_counts_when_provided(self):
        access = [("hash-1", "default", "/n/a.md", 0, 5), ("hash-2", "default", "/n/b.md", 4, 0)]
        assert self._base(access_rows=access) != self._base()

    def test_access_bump_drifts_index_but_not_corpus(self):
        low = self._base(access_rows=[("hash-1", "default", "/n/a.md", 0, 1)])
        high = self._base(access_rows=[("hash-1", "default", "/n/a.md", 0, 99)])
        assert low != high
        # access is not part of the corpus fingerprint
        assert corpus_fingerprint(_BASE_CORPUS) == corpus_fingerprint(_BASE_CORPUS)

    def test_access_swap_between_duplicate_content_drifts(self):
        # Two chunks share content_hash but differ by source/line; swapping their
        # access counts must register because boosting ranks per chunk.
        a = self._base(
            access_rows=[("dup", "default", "/n/a.md", 0, 5), ("dup", "default", "/n/b.md", 4, 1)]
        )
        b = self._base(
            access_rows=[("dup", "default", "/n/a.md", 0, 1), ("dup", "default", "/n/b.md", 4, 5)]
        )
        assert a != b


class TestCaseSetFingerprint:
    def _cases(self):
        return [
            {
                "case_id": "cid-1",
                "version": 1,
                "query_text": "q",
                "top_k": 5,
                "filters": {"namespace": None, "scope": None},
                "labels": [
                    {"content_hash": "h1", "judgment": "relevant"},
                    {"content_hash": "h2", "judgment": "not_relevant"},
                ],
            }
        ]

    def test_stable_and_label_order_independent(self):
        base = case_set_fingerprint(self._cases())
        shuffled = self._cases()
        shuffled[0]["labels"].reverse()
        assert case_set_fingerprint(shuffled) == base

    def test_label_edit_changes_fingerprint(self):
        base = case_set_fingerprint(self._cases())
        edited = self._cases()
        edited[0]["labels"][0]["judgment"] = "not_relevant"
        assert case_set_fingerprint(edited) != base

    def test_version_bump_changes_fingerprint(self):
        base = case_set_fingerprint(self._cases())
        bumped = self._cases()
        bumped[0]["version"] = 2
        assert case_set_fingerprint(bumped) != base

    def test_mixed_missing_and_present_case_id_does_not_crash(self):
        # Hand-built dicts can mix None and str case_ids; the None-safe sort must
        # not TypeError (None vs str is unorderable in Python 3).
        cases = [
            {
                "case_id": None,
                "version": 1,
                "query_text": "q",
                "top_k": 1,
                "filters": {},
                "labels": [{"content_hash": "h", "judgment": "relevant"}],
            },
            {
                "case_id": "cid",
                "version": 1,
                "query_text": "q",
                "top_k": 1,
                "filters": {},
                "labels": [{"content_hash": "h", "judgment": "relevant"}],
            },
        ]
        assert isinstance(case_set_fingerprint(cases), str)


class TestStorageReadHelpers:
    """The mixin's read helpers feed the pure functions on a real index."""

    async def test_read_helpers_drive_fingerprints(self, bm25_only_components):
        components, mem_dir = bm25_only_components
        (mem_dir / "note.md").write_text("# Title\n\nAlpha beta gamma content here.\n")
        await components.index_engine.index_path(mem_dir, recursive=True)
        storage = components.storage

        corpus_rows = storage.read_corpus_fingerprint_rows()
        assert corpus_rows  # at least one chunk indexed
        vector_rows = storage.read_vector_fingerprint_rows()  # empty in BM25-only
        fts_rows = storage.read_fts_fingerprint_rows()
        emb = storage.stored_embedding_info

        fp1 = index_fingerprint(corpus_rows, vector_rows, fts_rows, emb)
        fp2 = index_fingerprint(
            storage.read_corpus_fingerprint_rows(),
            storage.read_vector_fingerprint_rows(),
            storage.read_fts_fingerprint_rows(),
            emb,
        )
        assert fp1 == fp2  # deterministic across reads
        assert corpus_fingerprint(corpus_rows)

    async def test_update_chunk_line_ranges_metadata_refresh_drifts_corpus_and_index_fingerprints(
        self, bm25_only_components
    ):
        from dataclasses import replace as _dc_replace

        components, mem_dir = bm25_only_components
        note = mem_dir / "note.md"
        note.write_text("# Title\n\n```python\ndef run_job():\n    return 1\n```\n")
        await components.index_engine.index_path(mem_dir, recursive=True)
        storage = components.storage
        emb = storage.stored_embedding_info

        (stored_chunk,) = await storage.list_chunks_by_source(note, limit=None)
        base_corpus_fp = corpus_fingerprint(storage.read_corpus_fingerprint_rows())
        base_index_fp = index_fingerprint(
            storage.read_corpus_fingerprint_rows(),
            storage.read_vector_fingerprint_rows(),
            storage.read_fts_fingerprint_rows(),
            emb,
        )

        # Refresh ranking-relevant metadata sequentially (chaining stored_chunk so each
        # isolated field edit — including " python " -> "python" — must drift on its own,
        # while ASCII case "python" -> "PYTHON" stays SQLite NOCASE-equivalent).
        for field_kwargs in (
            {"end_line": stored_chunk.metadata.end_line + 5},
            {"language": " python "},
            {"language": "python"},
            {"overlap_before": 12, "overlap_after": 8},
            {"open_code_fence": "````python"},
        ):
            mutated_meta = _dc_replace(stored_chunk.metadata, **field_kwargs)
            updated_chunk = _dc_replace(stored_chunk, metadata=mutated_meta)
            assert await storage.update_chunk_line_ranges([updated_chunk]) == 1
            rows = storage.read_corpus_fingerprint_rows()
            new_corpus_fp = corpus_fingerprint(rows)
            new_index_fp = index_fingerprint(
                rows,
                storage.read_vector_fingerprint_rows(),
                storage.read_fts_fingerprint_rows(),
                emb,
            )
            assert new_corpus_fp != base_corpus_fp, field_kwargs
            assert new_index_fp != base_index_fp, field_kwargs
            stored_chunk = updated_chunk
            base_corpus_fp, base_index_fp = new_corpus_fp, new_index_fp

        upper_lang_chunk = _dc_replace(
            stored_chunk,
            metadata=_dc_replace(stored_chunk.metadata, language="PYTHON"),
        )
        assert await storage.update_chunk_line_ranges([upper_lang_chunk]) == 1
        assert corpus_fingerprint(storage.read_corpus_fingerprint_rows()) == base_corpus_fp

    async def test_stale_source_stem_cf_column_drifts_derived_index_fingerprint(
        self, bm25_only_components
    ):
        from memtomem.quality.state import current_fingerprints

        components, mem_dir = bm25_only_components
        note = mem_dir / "target_guide.md"
        note.write_text("# Guide\n\nCitation candidate stem check.\n")
        await components.index_engine.index_path(mem_dir, recursive=True)
        storage = components.storage

        before_fps, _ = current_fingerprints(storage, components.config)
        cited_before = await storage.bm25_search("target_guide.md", top_k=5)
        assert len(cited_before) == 1

        # Mutate ONLY the persisted derived column chunks.source_stem_cf to a
        # stale non-NULL stem (leaving source_file, content_hash, and chunks_fts
        # untouched): cited-path lookup stops matching target_guide.md, and the
        # derived-index fingerprint registers the drift while the logical corpus
        # fingerprint stays unchanged.
        db = storage._get_db()
        db.execute("UPDATE chunks SET source_stem_cf = 'stale_unrelated_stem'")
        db.commit()

        cited_after = await storage.bm25_search("target_guide.md", top_k=5)
        assert cited_after == []

        after_fps, _ = current_fingerprints(storage, components.config)
        assert after_fps["index"] != before_fps["index"]
        assert after_fps["corpus"] == before_fps["corpus"]

    async def test_same_filename_directory_move_preserves_source_stem_cf_and_fingerprint(
        self, tmp_path
    ):
        from memtomem.config import StorageConfig
        from memtomem.models import Chunk, ChunkMetadata, ChunkType
        from memtomem.storage import legacy_source_keys
        from memtomem.storage.sqlite_backend import SqliteBackend

        db_path = tmp_path / "move.db"
        storage = SqliteBackend(StorageConfig(sqlite_path=db_path), dimension=0)
        await storage.initialize()
        try:
            src_a = tmp_path / "a" / "plan.md"
            src_b = tmp_path / "b" / "plan.md"
            src_c = tmp_path / "c" / "plan.md"
            chunk = Chunk(
                content="Quarterly migration roadmap",
                metadata=ChunkMetadata(
                    source_file=src_a,
                    chunk_type=ChunkType.MARKDOWN_SECTION,
                ),
            )
            await storage.upsert_chunks([chunk])
            moved = await storage.update_chunks_scope_for_source(
                src_a, src_b, "project_shared", str(tmp_path)
            )
            assert moved == 1
            db = storage._get_db()
            assert db.execute("SELECT source_stem_cf FROM chunks").fetchall() == [("plan",)]

            # Also verify legacy_source_keys._move on a same-filename directory move
            legacy_source_keys._move(db, str(src_b.resolve()), str(src_c.resolve()))
            db.commit()
            assert db.execute("SELECT source_stem_cf FROM chunks").fetchall() == [("plan",)]

            fp_before_reopen = index_fingerprint(
                storage.read_corpus_fingerprint_rows(),
                storage.read_vector_fingerprint_rows(),
                storage.read_fts_fingerprint_rows(),
                _EMB,
            )
        finally:
            await storage.close()

        reopened = SqliteBackend(StorageConfig(sqlite_path=db_path), dimension=0)
        await reopened.initialize()
        try:
            fp_after_reopen = index_fingerprint(
                reopened.read_corpus_fingerprint_rows(),
                reopened.read_vector_fingerprint_rows(),
                reopened.read_fts_fingerprint_rows(),
                _EMB,
            )
            assert fp_after_reopen == fp_before_reopen
        finally:
            await reopened.close()


class TestEntityRowsFingerprint:
    """Entity rows are a ranking input only when the Stage-7b boost is on."""

    def _base(self, **kw):
        return index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, _EMB, **kw)

    def test_entity_rows_only_count_when_provided(self):
        rows = [("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        assert self._base(entity_rows=rows) != self._base()

    def test_value_change_drifts(self):
        a = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        )
        b = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "duckdb", 0.9)]
        )
        assert a != b

    def test_type_change_drifts(self):
        a = self._base(entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "rust", 0.9)])
        b = self._base(entity_rows=[("hash-1", "default", "/n/a.md", 0, "concept", "rust", 0.9)])
        assert a != b

    def test_confidence_change_drifts(self):
        # The hasher keeps confidence: a raw change can cross some candidate
        # profile's min_confidence floor. Normalizing it past that gate is
        # quality/state.py's job (see TestGatedConfidenceNormalization), so the
        # profile-independent snapshot in experiment.py stays able to see a
        # concurrent writer nudging a value.
        a = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        )
        b = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.5)]
        )
        assert a != b

    def test_case_only_difference_is_not_drift(self):
        # Matching is case-insensitive, so these two indexes rank identically.
        a = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "SQLite", 0.9)]
        )
        b = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        )
        assert a == b

    def test_duplicate_rows_are_not_drift(self):
        # A namespace merge can duplicate rows, but the boost reads them through
        # SELECT DISTINCT and counts distinct keys — duplicates cannot change a
        # ranking, so they must not read as drift.
        one = [("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        assert self._base(entity_rows=one) == self._base(entity_rows=one * 2)

    def test_swap_between_duplicate_content_drifts(self):
        # Same content hash, different chunk identity — the boost ranks per
        # chunk, so moving an entity between them is drift.
        a = self._base(
            entity_rows=[
                ("dup", "default", "/n/a.md", 0, "technology", "sqlite", 0.9),
                ("dup", "default", "/n/b.md", 4, "technology", "duckdb", 0.9),
            ]
        )
        b = self._base(
            entity_rows=[
                ("dup", "default", "/n/a.md", 0, "technology", "duckdb", 0.9),
                ("dup", "default", "/n/b.md", 4, "technology", "sqlite", 0.9),
            ]
        )
        assert a != b

    def test_row_order_is_irrelevant(self):
        rows = [
            ("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9),
            ("hash-2", "default", "/n/b.md", 4, "person", "@alice", 0.7),
        ]
        assert self._base(entity_rows=rows) == self._base(entity_rows=list(reversed(rows)))


class TestEntityBoostProfileKnob:
    def test_disabled_collapses_to_flag(self):
        from memtomem.config import Mem2MemConfig

        _, knobs = profile_fingerprint(Mem2MemConfig())
        assert knobs["entity_boost"] == {"enabled": False}

    def test_enabled_exposes_params(self):
        from memtomem.config import EntityBoostConfig, Mem2MemConfig

        config = Mem2MemConfig()
        config.entity_boost = EntityBoostConfig(enabled=True, max_boost=1.8, min_confidence=0.6)
        _, knobs = profile_fingerprint(config)
        assert knobs["entity_boost"]["max_boost"] == 1.8
        assert knobs["entity_boost"]["min_confidence"] == 0.6
        # Canonicalized to sorted-unique by the config validator — extraction
        # consumes them as a set, so declaration order must not reach the hash.
        assert knobs["entity_boost"]["query_entity_types"] == ["date", "person", "technology"]

    def test_knob_change_drifts_profile_fingerprint(self):
        from memtomem.config import EntityBoostConfig, Mem2MemConfig

        a, b = Mem2MemConfig(), Mem2MemConfig()
        a.entity_boost = EntityBoostConfig(enabled=True, max_boost=1.5)
        b.entity_boost = EntityBoostConfig(enabled=True, max_boost=2.0)
        assert profile_fingerprint(a)[0] != profile_fingerprint(b)[0]


class TestEntityFoldingParity:
    """The fingerprint's fold must be SQLite's, or it lies in one direction."""

    def _base(self, **kw):
        return index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, _EMB, **kw)

    def test_ascii_case_difference_is_not_drift(self):
        # SQLite NOCASE matches these, so they rank identically.
        a = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "SQLite", 0.9)]
        )
        b = self._base(
            entity_rows=[("hash-1", "default", "/n/a.md", 0, "technology", "sqlite", 0.9)]
        )
        assert a == b

    def test_non_ascii_case_difference_is_drift(self):
        # SQLite does NOT match these, so they rank differently — a Python
        # str.lower() fold would have collapsed them into one fingerprint.
        a = self._base(entity_rows=[("hash-1", "default", "/n/a.md", 0, "concept", "Éclair", 0.9)])
        b = self._base(entity_rows=[("hash-1", "default", "/n/a.md", 0, "concept", "éclair", 0.9)])
        assert a != b


class TestGatedConfidenceNormalization:
    """Which layer applies min_confidence, and what each one may forget.

    quality/state.py filters by the *candidate config's* floor and then
    normalizes the surviving values away — presence-only ranking cannot tell
    0.7 from 0.9. quality/experiment.py's shared snapshot must NOT do that: it
    exists to catch a concurrent writer, and a confidence nudge can cross some
    other profile's floor.
    """

    def _rows(self, conf, etype="technology"):
        return [("hash-1", "default", "/n/a.md", 0, etype, "sqlite", conf)]

    def _fp(self, storage_rows, config):
        from unittest.mock import MagicMock

        from memtomem.quality.state import current_fingerprints

        storage = MagicMock()
        storage.read_corpus_fingerprint_rows.return_value = _BASE_CORPUS
        storage.read_vector_fingerprint_rows.return_value = _VECTORS
        storage.read_fts_fingerprint_rows.return_value = _FTS
        storage.stored_embedding_info = _EMB
        storage.read_link_topology_rows.return_value = []
        storage.read_access_counts.return_value = []
        storage.read_entity_rows.return_value = storage_rows
        return current_fingerprints(storage, config)[0]["index"]

    def _config(self, *, min_confidence=0.0, types=None):
        from memtomem.config import EntityBoostConfig, Mem2MemConfig

        cfg = Mem2MemConfig()
        cfg.entity_boost = EntityBoostConfig(
            enabled=True,
            min_confidence=min_confidence,
            query_entity_types=types or ["technology", "person", "date"],
        )
        return cfg

    def test_above_floor_values_are_equivalent(self):
        cfg = self._config(min_confidence=0.6)
        assert self._fp(self._rows(0.7), cfg) == self._fp(self._rows(0.9), cfg)

    def test_crossing_the_floor_is_drift(self):
        cfg = self._config(min_confidence=0.6)
        assert self._fp(self._rows(0.5), cfg) != self._fp(self._rows(0.7), cfg)

    def test_inactive_type_is_excluded(self):
        cfg = self._config(types=["person"])
        # A technology row cannot be matched by a person-only config.
        assert self._fp(self._rows(0.9), cfg) == self._fp([], cfg)

    def test_disabled_boost_folds_no_entity_rows(self):
        from memtomem.config import Mem2MemConfig

        off = Mem2MemConfig()
        assert off.entity_boost.enabled is False
        assert self._fp(self._rows(0.9), off) == self._fp([], off)

    def test_shared_snapshot_keeps_raw_confidence(self):
        # experiment.py passes ungated rows straight through, so the hasher
        # itself must retain confidence.
        from memtomem.quality.fingerprints import index_fingerprint

        a = index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, _EMB, entity_rows=self._rows(0.5))
        b = index_fingerprint(_BASE_CORPUS, _VECTORS, _FTS, _EMB, entity_rows=self._rows(0.9))
        assert a != b


def test_rerank_timeout_changes_the_profile_fingerprint():
    """A shorter timeout can flip reranked output into the fused fallback,
    so two runs differing only in rerank.timeout_s must not share a profile
    fingerprint — and with the stage disabled the knob must not leak in."""
    from memtomem.config import Mem2MemConfig
    from memtomem.quality.fingerprints import profile_fingerprint

    a = Mem2MemConfig()
    a.rerank.enabled = True
    b = Mem2MemConfig()
    b.rerank.enabled = True
    b.rerank.timeout_s = 5.0
    assert profile_fingerprint(a)[0] != profile_fingerprint(b)[0]

    off_a = Mem2MemConfig()
    off_b = Mem2MemConfig()
    off_b.rerank.timeout_s = 5.0
    assert profile_fingerprint(off_a)[0] == profile_fingerprint(off_b)[0]


class TestCodeRankingProfileKnobs:
    def test_decay_exempt_code_chunks_fingerprint_gating(self):
        # Inactive decay ignores exempt_code_chunks (dead param).
        off_a = Mem2MemConfig()
        off_b = Mem2MemConfig()
        off_b.decay.exempt_code_chunks = True
        assert profile_fingerprint(off_a)[0] == profile_fingerprint(off_b)[0]

        # Active decay with default exempt_code_chunks=False omits the key for
        # backward fingerprint stability; enabling exempt_code_chunks=True drifts.
        on_default = Mem2MemConfig()
        on_default.decay.enabled = True
        fp_default, knobs_default = profile_fingerprint(on_default)
        assert knobs_default["decay"] == {
            "enabled": True,
            "half_life_days": on_default.decay.half_life_days,
        }

        on_exempt = Mem2MemConfig()
        on_exempt.decay.enabled = True
        on_exempt.decay.exempt_code_chunks = True
        fp_exempt, knobs_exempt = profile_fingerprint(on_exempt)
        assert fp_exempt != fp_default
        assert knobs_exempt["decay"]["exempt_code_chunks"] is True

    def test_symbol_boost_fingerprint_gating(self):
        # When symbol_boost_enabled is False, symbol_max_boost is dead.
        off_a = Mem2MemConfig()
        off_b = Mem2MemConfig()
        off_b.entity_boost.symbol_max_boost = 1.9
        assert profile_fingerprint(off_a)[0] == profile_fingerprint(off_b)[0]

        # Enabling symbol_boost_enabled (even with entity_boost.enabled=False)
        # activates Stage 7b symbol boosting and drifts the profile fingerprint.
        sym_a = Mem2MemConfig()
        sym_a.entity_boost.symbol_boost_enabled = True
        fp_a, knobs_a = profile_fingerprint(sym_a)
        assert fp_a != profile_fingerprint(off_a)[0]
        assert knobs_a["entity_boost"] == {
            "enabled": False,
            "symbol_boost_enabled": True,
            "symbol_max_boost": 1.35,
        }

        sym_b = Mem2MemConfig()
        sym_b.entity_boost.symbol_boost_enabled = True
        sym_b.entity_boost.symbol_max_boost = 1.7
        assert profile_fingerprint(sym_b)[0] != fp_a
