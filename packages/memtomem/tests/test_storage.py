"""Tests for storage backend operations."""

import dataclasses
import json
import sqlite3
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from helpers import make_chunk as _make_chunk
from memtomem.models import Chunk, ChunkMetadata, ChunkType, SearchResult
from memtomem.search.pipeline import _matches_metadata
from memtomem.storage.base import SearchMetadataFilter
from memtomem.storage.sqlite_backend import _classify_startup_error
from memtomem.storage.sqlite_helpers import norm_path


class TestChunkCRUD:
    @pytest.mark.asyncio
    async def test_upsert_and_get(self, storage):
        chunk = _make_chunk("hello world")
        await storage.upsert_chunks([chunk])
        result = await storage.get_chunk(chunk.id)
        assert result is not None
        assert result.content == "hello world"

    @pytest.mark.asyncio
    async def test_delete_chunks(self, storage):
        chunk = _make_chunk()
        await storage.upsert_chunks([chunk])
        deleted = await storage.delete_chunks([chunk.id])
        assert deleted == 1
        assert await storage.get_chunk(chunk.id) is None

    @pytest.mark.asyncio
    async def test_get_nonexistent(self, storage):
        result = await storage.get_chunk(uuid4())
        assert result is None

    @pytest.mark.asyncio
    async def test_update_chunk_line_ranges_leaves_payload_and_indexes_untouched(self, storage):
        chunk = _make_chunk("line refresh payload")
        chunk.embedding = [0.1] * 1024
        await storage.upsert_chunks([chunk])
        await storage.increment_access([chunk.id])

        db = storage._get_db()
        before = db.execute(
            "SELECT rowid, content, content_hash, updated_at, access_count, "
            "start_line, end_line FROM chunks WHERE id=?",
            (str(chunk.id),),
        ).fetchone()
        before_fts = db.execute(
            "SELECT content, source_file FROM chunks_fts WHERE rowid=?", (before[0],)
        ).fetchone()
        before_vec = db.execute(
            "SELECT embedding FROM chunks_vec WHERE rowid=?", (before[0],)
        ).fetchone()

        chunk.metadata = dataclasses.replace(
            chunk.metadata, start_line=40, end_line=45, source_span_hash="a" * 64
        )
        assert await storage.update_chunk_line_ranges([chunk]) == 1
        assert await storage.update_chunk_line_ranges([chunk]) == 0

        after = db.execute(
            "SELECT rowid, content, content_hash, updated_at, access_count, "
            "start_line, end_line FROM chunks WHERE id=?",
            (str(chunk.id),),
        ).fetchone()
        assert after[:5] == before[:5]
        assert after[5:] == (40, 45)
        refreshed = await storage.get_chunk(chunk.id)
        assert refreshed.metadata.source_span_hash == "a" * 64
        # Evidence-only changes use this same cheap path (#2371).
        chunk.metadata = dataclasses.replace(chunk.metadata, source_span_hash="b" * 64)
        assert await storage.update_chunk_line_ranges([chunk]) == 1
        refreshed = await storage.get_chunk(chunk.id)
        assert refreshed.metadata.source_span_hash == "b" * 64
        assert (
            db.execute(
                "SELECT content, source_file FROM chunks_fts WHERE rowid=?", (after[0],)
            ).fetchone()
            == before_fts
        )
        assert (
            db.execute("SELECT embedding FROM chunks_vec WHERE rowid=?", (after[0],)).fetchone()
            == before_vec
        )

    @pytest.mark.asyncio
    async def test_update_chunk_metadata_leaves_payload_and_indexes_untouched(self, storage):
        """The metadata sibling of the line-range refresh: tags + validity."""
        chunk = _make_chunk("tag refresh payload")
        chunk.embedding = [0.1] * 1024
        chunk.metadata = dataclasses.replace(chunk.metadata, tags=("alpha",))
        await storage.upsert_chunks([chunk])
        await storage.increment_access([chunk.id])

        db = storage._get_db()
        before = db.execute(
            "SELECT rowid, content, content_hash, updated_at, access_count, "
            "start_line, end_line, tags, valid_from_unix, valid_to_unix "
            "FROM chunks WHERE id=?",
            (str(chunk.id),),
        ).fetchone()
        before_fts = db.execute(
            "SELECT content, source_file FROM chunks_fts WHERE rowid=?", (before[0],)
        ).fetchone()
        before_vec = db.execute(
            "SELECT embedding FROM chunks_vec WHERE rowid=?", (before[0],)
        ).fetchone()

        chunk.metadata = dataclasses.replace(chunk.metadata, tags=("bravo",))
        assert await storage.update_chunk_metadata([chunk]) == 1
        assert await storage.update_chunk_metadata([chunk]) == 0

        after = db.execute(
            "SELECT rowid, content, content_hash, updated_at, access_count, "
            "start_line, end_line, tags, valid_from_unix, valid_to_unix "
            "FROM chunks WHERE id=?",
            (str(chunk.id),),
        ).fetchone()
        assert after[:7] == before[:7], "only the metadata columns may move"
        assert json.loads(after[7]) == ["bravo"]
        assert after[8:] == before[8:], "validity was not edited, so it must not move"
        assert (
            db.execute(
                "SELECT content, source_file FROM chunks_fts WHERE rowid=?", (after[0],)
            ).fetchone()
            == before_fts
        )
        assert (
            db.execute("SELECT embedding FROM chunks_vec WHERE rowid=?", (after[0],)).fetchone()
            == before_vec
        )

    @pytest.mark.asyncio
    async def test_update_chunk_metadata_ignores_tag_order_and_rewrites_corrupt_json(self, storage):
        chunk = _make_chunk("tag order payload")
        chunk.metadata = dataclasses.replace(chunk.metadata, tags=("a", "b"))
        await storage.upsert_chunks([chunk])
        db = storage._get_db()

        db.execute("UPDATE chunks SET tags=? WHERE id=?", ('["b", "a"]', str(chunk.id)))
        db.commit()
        assert await storage.update_chunk_metadata([chunk]) == 0, "order alone is not a change"

        db.execute("UPDATE chunks SET tags=? WHERE id=?", ("not json", str(chunk.id)))
        db.commit()
        assert await storage.update_chunk_metadata([chunk]) == 1, "corrupt tags are rewritten"
        assert json.loads(
            db.execute("SELECT tags FROM chunks WHERE id=?", (str(chunk.id),)).fetchone()[0]
        ) == ["a", "b"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "tags"),
        [
            ('{"a": 1, "b": 2}', ("a", "b")),  # iterates as its keys
            ('"ab"', ("a", "b")),  # iterates as its characters
            ("{}", ()),
            ('""', ()),
            ('[{"a": 1}]', ("a",)),  # an array a set cannot hold
        ],
    )
    async def test_update_chunk_metadata_rewrites_a_value_that_holds_no_tag_set(
        self, storage, stored, tags
    ):
        chunk = _make_chunk("unusable tags payload")
        chunk.metadata = dataclasses.replace(chunk.metadata, tags=tags)
        await storage.upsert_chunks([chunk])
        db = storage._get_db()
        db.execute("UPDATE chunks SET tags=? WHERE id=?", (stored, str(chunk.id)))
        db.commit()

        assert await storage.update_chunk_metadata([chunk]) == 1
        assert await storage.update_chunk_metadata([chunk]) == 0
        assert json.loads(
            db.execute("SELECT tags FROM chunks WHERE id=?", (str(chunk.id),)).fetchone()[0]
        ) == list(tags)

    @pytest.mark.asyncio
    async def test_update_chunk_metadata_refreshes_the_validity_window(self, storage):
        """The frontmatter validity window is metadata too (#2140)."""
        chunk = _make_chunk("validity refresh payload")
        chunk.metadata = dataclasses.replace(
            chunk.metadata, valid_from_unix=1000, valid_to_unix=2000
        )
        await storage.upsert_chunks([chunk])
        db = storage._get_db()

        chunk.metadata = dataclasses.replace(
            chunk.metadata, valid_from_unix=1000, valid_to_unix=9999
        )
        assert await storage.update_chunk_metadata([chunk]) == 1
        assert await storage.update_chunk_metadata([chunk]) == 0

        assert db.execute(
            "SELECT valid_from_unix, valid_to_unix FROM chunks WHERE id=?", (str(chunk.id),)
        ).fetchone() == (1000, 9999)

    @pytest.mark.asyncio
    async def test_update_chunk_metadata_clears_a_dropped_validity_bound(self, storage):
        """Dropping the frontmatter key means unbounded, not "leave as is"."""
        chunk = _make_chunk("validity clear payload")
        chunk.metadata = dataclasses.replace(
            chunk.metadata, valid_from_unix=1000, valid_to_unix=2000
        )
        await storage.upsert_chunks([chunk])

        chunk.metadata = dataclasses.replace(
            chunk.metadata, valid_from_unix=None, valid_to_unix=None
        )
        assert await storage.update_chunk_metadata([chunk]) == 1

        assert storage._get_db().execute(
            "SELECT valid_from_unix, valid_to_unix FROM chunks WHERE id=?", (str(chunk.id),)
        ).fetchone() == (None, None)

    @pytest.mark.asyncio
    async def test_get_chunk_index_state_carries_tags_and_validity(self, storage):
        chunk = _make_chunk("index state payload")
        chunk.metadata = dataclasses.replace(
            chunk.metadata, tags=("alpha",), valid_from_unix=10, valid_to_unix=20
        )
        await storage.upsert_chunks([chunk])

        state = await storage.get_chunk_index_state(chunk.metadata.source_file)

        assert state[str(chunk.id)] == (
            chunk.content_hash,
            tuple(chunk.metadata.heading_hierarchy),
            ("alpha",),
            10,
            20,
            "",
        )

    @pytest.mark.asyncio
    async def test_update_chunk_line_ranges_swaps_duplicate_hash_positions(self, storage):
        source = Path("/tmp/same-hash.md")
        first = _make_chunk("same body", source=source)
        second = _make_chunk("same body", source=source)
        second.content_hash = first.content_hash
        assert first.content_hash == second.content_hash
        first.metadata = dataclasses.replace(first.metadata, start_line=10, end_line=10)
        second.metadata = dataclasses.replace(second.metadata, start_line=20, end_line=20)
        await storage.upsert_chunks([first, second])

        first.metadata = dataclasses.replace(first.metadata, start_line=20, end_line=20)
        second.metadata = dataclasses.replace(second.metadata, start_line=10, end_line=10)
        assert await storage.update_chunk_line_ranges([first, second]) == 2

        refreshed_first = await storage.get_chunk(first.id)
        refreshed_second = await storage.get_chunk(second.id)
        assert refreshed_first is not None and refreshed_first.metadata.start_line == 20
        assert refreshed_second is not None and refreshed_second.metadata.start_line == 10


class TestSearchMetadataFilters:
    def test_post_filter_treats_legacy_naive_timestamp_as_utc(self):
        created_at = datetime(2026, 7, 12, 12, 0)
        chunk = _make_chunk("legacy timestamp")
        chunk.created_at = created_at
        result = SearchResult(chunk=chunk, score=1.0, rank=1, source="bm25")

        assert _matches_metadata(
            result,
            SearchMetadataFilter(
                created_from=datetime(2026, 7, 12, 11, 0, tzinfo=UTC),
                created_before=datetime(2026, 7, 12, 13, 0, tzinfo=UTC),
            ),
        )

    def test_post_filter_uses_a_precomputed_source_set(self, monkeypatch):
        """The stage normalizes ``source_exact`` once, not once per result."""
        from memtomem.search import pipeline

        chunk = _make_chunk("kept")
        result = SearchResult(chunk=chunk, score=1.0, rank=1, source="bm25")
        source = str(chunk.metadata.source_file)
        metadata_filter = SearchMetadataFilter(source_exact=(source, "/elsewhere.md"))
        allowed = {norm_path(Path(value)) for value in metadata_filter.source_exact}

        calls: list[Path] = []
        real = pipeline.norm_path

        def counting(path):
            calls.append(path)
            return real(path)

        monkeypatch.setattr(pipeline, "norm_path", counting)
        assert _matches_metadata(result, metadata_filter, allowed_sources=allowed)
        assert calls == [chunk.metadata.source_file]
        assert not _matches_metadata(
            result,
            SearchMetadataFilter(source_exact=("/elsewhere.md",)),
            allowed_sources={norm_path(Path("/elsewhere.md"))},
        )

    @pytest.mark.asyncio
    async def test_search_normalizes_source_exact_once_per_query(self, components, monkeypatch):
        """The post-filter stage builds the ``source_exact`` set once, then reuses it."""
        from memtomem.search import pipeline as pipeline_module

        storage, pipeline = components.storage, components.search_pipeline
        chunks = [_make_chunk(f"shared needle {i}", source=f"s{i % 2}.md") for i in range(6)]
        await storage.upsert_chunks(chunks)
        # Spelled with ``..`` so a call normalizing a filter value is told apart
        # from the per-result calls on the stored source, on every platform.
        sources = sorted(
            {
                str(
                    c.metadata.source_file.parent
                    / ".."
                    / c.metadata.source_file.parent.name
                    / c.metadata.source_file.name
                )
                for c in chunks
            }
        )

        calls: list[Path] = []
        real = pipeline_module.norm_path

        def counting(path):
            calls.append(Path(path))
            return real(path)

        monkeypatch.setattr(pipeline_module, "norm_path", counting)
        results, _ = await pipeline.search("shared needle", source_exact=sources, record=False)

        assert len(results) >= 3
        for source in sources:
            assert calls.count(Path(source)) == 1, (source, calls.count(Path(source)))

    @pytest.mark.asyncio
    async def test_bm25_applies_exact_source_type_and_date_before_limit(self, storage):
        now = datetime.now(UTC)
        excluded = _make_chunk("shared marker", source="outside,comma.md")
        included = _make_chunk("shared marker", source="inside.md")
        excluded.metadata = dataclasses.replace(excluded.metadata, chunk_type=ChunkType.RAW_TEXT)
        included.metadata = dataclasses.replace(
            included.metadata, chunk_type=ChunkType.MARKDOWN_SECTION
        )
        excluded.created_at = now - timedelta(days=30)
        included.created_at = now
        await storage.upsert_chunks([excluded, included])

        results = await storage.bm25_search(
            "shared",
            top_k=1,
            metadata_filter=SearchMetadataFilter(
                source_exact=(str(included.metadata.source_file),),
                chunk_types=(ChunkType.MARKDOWN_SECTION.value,),
                created_from=now - timedelta(days=1),
                created_before=now + timedelta(days=1),
            ),
        )

        assert [result.chunk.id for result in results] == [included.id]

    @pytest.mark.asyncio
    async def test_bm25_source_exact_accepts_sets_beyond_historic_variable_limit(self, storage):
        """#2184: ``source_exact`` binds one JSON array through
        ``json_each``, so a set larger than the historic 999
        bound-variable default (the rescue leg can push a whole
        boost-source set through here) must not break the query."""
        included = _make_chunk("shared marker", source="inside.md")
        await storage.upsert_chunks([included])

        # Make the pin real (Codex review): this runtime's default
        # bound-variable limit is 32766, which would let an ``IN (?,…)``
        # regression pass at 1201 values — lower the limit below the
        # input size on every connection the query can run on.
        for conn in [storage._get_db(), *storage._read_pool]:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        decoys = tuple(f"/nowhere/decoy_{i}.md" for i in range(1200))
        results = await storage.bm25_search(
            "shared",
            top_k=5,
            metadata_filter=SearchMetadataFilter(
                source_exact=decoys + (str(included.metadata.source_file),)
            ),
        )

        assert [result.chunk.id for result in results] == [included.id]


class TestTagsAnyFilter:
    """#2191: ``tag_filter`` selects at retrieval instead of after the cap."""

    @pytest.mark.asyncio
    async def test_bm25_selects_a_rare_tag_the_ranking_cap_would_have_dropped(self, storage):
        """The regression the issue exists for.

        The tagged chunk matches the query only weakly, so it ranks below
        every decoy. Filtering after a ``top_k=3`` cap returned nothing;
        selecting in SQL returns the one matching row.
        """
        decoys = [
            _make_chunk(f"shared shared shared marker {i}", source=f"decoy{i}.md")
            for i in range(10)
        ]
        rare = _make_chunk("shared", source="rare.md", tags=("needle",))
        await storage.upsert_chunks([*decoys, rare])

        results = await storage.bm25_search(
            "shared",
            top_k=3,
            metadata_filter=SearchMetadataFilter(tags_any=("needle",)),
        )

        assert [result.chunk.id for result in results] == [rare.id]

    @pytest.mark.asyncio
    async def test_bm25_tags_any_matches_any_of_the_requested_tags(self, storage):
        alpha = _make_chunk("shared marker", source="a.md", tags=("alpha",))
        beta = _make_chunk("shared marker", source="b.md", tags=("beta",))
        gamma = _make_chunk("shared marker", source="c.md", tags=("gamma",))
        await storage.upsert_chunks([alpha, beta, gamma])

        results = await storage.bm25_search(
            "shared",
            top_k=10,
            metadata_filter=SearchMetadataFilter(tags_any=("alpha", "beta")),
        )

        assert {result.chunk.id for result in results} == {alpha.id, beta.id}

    @pytest.mark.asyncio
    async def test_bm25_empty_tags_any_does_not_filter(self, storage):
        """``tag_filter=","`` parses to no tags and must stay a no-op."""
        tagged = _make_chunk("shared marker", source="a.md", tags=("alpha",))
        untagged = _make_chunk("shared marker", source="b.md")
        await storage.upsert_chunks([tagged, untagged])

        results = await storage.bm25_search(
            "shared", top_k=10, metadata_filter=SearchMetadataFilter(tags_any=())
        )

        assert {result.chunk.id for result in results} == {tagged.id, untagged.id}

    @pytest.mark.asyncio
    async def test_bm25_tags_any_composes_with_source_exact(self, storage):
        wanted = _make_chunk("shared marker", source="inside.md", tags=("alpha",))
        wrong_source = _make_chunk("shared marker", source="outside.md", tags=("alpha",))
        wrong_tag = _make_chunk("shared marker", source="inside.md", tags=("beta",))
        await storage.upsert_chunks([wanted, wrong_source, wrong_tag])

        results = await storage.bm25_search(
            "shared",
            top_k=10,
            metadata_filter=SearchMetadataFilter(
                source_exact=(str(wanted.metadata.source_file),), tags_any=("alpha",)
            ),
        )

        assert [result.chunk.id for result in results] == [wanted.id]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "stored",
        ["not json at all", '"alpha"', '{"key": "alpha"}', "null", "123"],
        ids=["malformed", "scalar-string", "object", "null", "number"],
    )
    async def test_a_non_array_tags_column_is_excluded_not_raised(self, storage, stored):
        """``json_each`` aborts on malformed input and mis-iterates valid
        non-arrays (a string by character, an object by value), so the SQL
        guards both shapes — matching ``_row_to_chunk``, which degrades
        anything that is not a JSON array to no tags at all."""
        corrupt = _make_chunk("shared marker", source="corrupt.md")
        healthy = _make_chunk("shared marker", source="healthy.md", tags=("alpha",))
        await storage.upsert_chunks([corrupt, healthy])
        db = storage._get_db()
        db.execute("UPDATE chunks SET tags=? WHERE id=?", (stored, str(corrupt.id)))
        db.commit()

        results = await storage.bm25_search(
            "shared", top_k=10, metadata_filter=SearchMetadataFilter(tags_any=("alpha",))
        )

        assert [result.chunk.id for result in results] == [healthy.id]
        recalled = await storage.recall_chunks(limit=10, tag_filter="alpha")
        assert [chunk.id for chunk in recalled] == [healthy.id]
        # The SQL guard alone would leave the reader untested — it excludes
        # the row before ``_row_to_chunk`` ever decodes it. Read the row
        # directly: the two sides have to agree on what "no tags" means, or
        # dense (which intersects in Python) would match a shape BM25 skips.
        assert (await storage.get_chunk(corrupt.id)).metadata.tags == ()

    @pytest.mark.asyncio
    async def test_tags_any_accepts_sets_beyond_historic_variable_limit(self, storage):
        """One bound JSON array, like ``source_exact`` (#2184) — not one
        placeholder per tag, which ``recall_chunks`` used to emit."""
        included = _make_chunk("shared marker", source="inside.md", tags=("needle",))
        await storage.upsert_chunks([included])
        for conn in [storage._get_db(), *storage._read_pool]:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)

        decoys = tuple(f"decoy-{i}" for i in range(1200))
        results = await storage.bm25_search(
            "shared",
            top_k=5,
            metadata_filter=SearchMetadataFilter(tags_any=decoys + ("needle",)),
        )
        recalled = await storage.recall_chunks(limit=5, tag_filter=",".join(decoys + ("needle",)))

        assert [result.chunk.id for result in results] == [included.id]
        assert [chunk.id for chunk in recalled] == [included.id]

    @pytest.mark.asyncio
    async def test_recall_ands_its_tag_filter_with_a_metadata_filter(self, storage):
        """Both carry tags; a caller passing both means "and", as every
        other pair of filters does. Folding one into the other would
        silently drop a constraint."""
        both = _make_chunk("marker", source="a.md", tags=("alpha", "beta"))
        only_alpha = _make_chunk("marker", source="b.md", tags=("alpha",))
        only_beta = _make_chunk("marker", source="c.md", tags=("beta",))
        await storage.upsert_chunks([both, only_alpha, only_beta])

        recalled = await storage.recall_chunks(
            limit=10,
            tag_filter="alpha",
            metadata_filter=SearchMetadataFilter(tags_any=("beta",)),
        )

        assert [chunk.id for chunk in recalled] == [both.id]

    @pytest.mark.asyncio
    async def test_dense_applies_tags_any_without_pushing_it_into_the_knn_sql(
        self, storage, monkeypatch
    ):
        """The #2221 asymmetry, for tags.

        A tag predicate inside the KNN subquery would make the adaptive
        over-fetch escalate until enough tagged rows survived — a full
        vector-table scan for exactly the rare tag this feature targets.
        Dense therefore filters after its bounded pass: the SQL must not
        mention tags, and the caller must still get only matching rows.
        """
        import memtomem.storage.sqlite_backend as backend

        compiled: list[str] = []
        original = backend._metadata_filter_sql

        def _spy(metadata_filter, *, column_alias=""):
            frag, params = original(metadata_filter, column_alias=column_alias)
            compiled.append(frag)
            return frag, params

        monkeypatch.setattr(backend, "_metadata_filter_sql", _spy)

        tagged = _make_chunk("marker", source="a.md", tags=("alpha",))
        untagged = _make_chunk("marker", source="b.md")
        dim = storage._dimension
        tagged.embedding = [0.1] * dim
        untagged.embedding = [0.1] * dim
        await storage.upsert_chunks([tagged, untagged])

        results = await storage.dense_search(
            [0.1] * dim,
            top_k=10,
            metadata_filter=SearchMetadataFilter(tags_any=("alpha",)),
        )

        assert [result.chunk.id for result in results] == [tagged.id]
        assert compiled, "dense_search did not compile a metadata fragment"
        assert all("tags" not in frag for frag in compiled), (
            "the tag predicate reached the dense SQL — it would escalate the "
            "adaptive KNN over-fetch into a full vector scan (#2184/#2191)"
        )
        # Ranks are re-numbered after filtering, not left with the gaps the
        # dropped rows would otherwise leave behind.
        assert [result.rank for result in results] == [1]

    @pytest.mark.asyncio
    async def test_dense_keeps_a_tagged_row_ranked_past_top_k(self, storage):
        """The dense half of #2191, and the reason the outer ``LIMIT`` moved.

        Nearer untagged rows fill the whole response window, so a ``LIMIT
        top_k`` in SQL would cut the tagged row before the Python tag pass
        ever saw it — the same "trimmed a pool it never entered" failure,
        one layer down. The row stays well inside the first inner KNN pass,
        so no escalation is needed to find it.
        """
        dim = storage._dimension
        top_k = 3
        chunks = []
        for i in range(8):
            near = _make_chunk(f"near {i}", source=f"near{i}.md")
            near.embedding = [0.1] * dim
            chunks.append(near)
        # Slightly farther, so it sorts behind every untagged row above.
        tagged = _make_chunk("far", source="far.md", tags=("needle",))
        tagged.embedding = [0.2] + [0.1] * (dim - 1)
        chunks.append(tagged)
        await storage.upsert_chunks(chunks)

        knn_statements: list[str] = []

        def _trace(statement: str) -> None:
            if "chunks_vec" in statement and "MATCH" in statement:
                knn_statements.append(statement)

        # Any connection in the read pool can serve the query.
        traced = [storage._get_db(), *storage._read_pool]
        for conn in traced:
            conn.set_trace_callback(_trace)
        try:
            results = await storage.dense_search(
                [0.1] * dim,
                top_k=top_k,
                metadata_filter=SearchMetadataFilter(tags_any=("needle",)),
            )
        finally:
            for conn in traced:
                conn.set_trace_callback(None)

        assert [result.chunk.id for result in results] == [tagged.id]
        assert len(knn_statements) == 1, (
            "the tag filter drove another KNN attempt — escalation must be "
            "judged on the untagged candidate count (#2184/#2221)"
        )

    @pytest.mark.asyncio
    async def test_dense_source_filter_stays_out_of_adaptive_knn_sql(self, storage, monkeypatch):
        """A rare source match must not drive KNN all the way to its ceiling.

        The fake row count makes the escalation schedule larger than this
        fixture's candidate set. If the source predicate is pushed into the
        outer SQL, only one row survives and every scheduled K is attempted;
        when filtering happens after the bounded pass, the first unfiltered
        candidate pool is already large enough and the loop stops.
        """
        dim = storage._dimension
        chunks = []
        for i in range(8):
            near = _make_chunk(f"near {i}", source=f"other-{i}.md")
            near.embedding = [0.1] * dim
            chunks.append(near)
        target = _make_chunk("target", source="notes/target.md")
        target.embedding = [0.2] + [0.1] * (dim - 1)
        chunks.append(target)
        await storage.upsert_chunks(chunks)

        monkeypatch.setattr(storage, "_cached_vec_row_count", lambda _db: 10_000)
        knn_statements: list[str] = []

        def _trace(statement: str) -> None:
            if "chunks_vec" in statement and "MATCH" in statement:
                knn_statements.append(statement)

        traced = [storage._get_db(), *storage._read_pool]
        for conn in traced:
            conn.set_trace_callback(_trace)
        try:
            results = await storage.dense_search(
                [0.1] * dim,
                top_k=3,
                source_filter="target.md",
            )
        finally:
            for conn in traced:
                conn.set_trace_callback(None)

        assert [result.chunk.id for result in results] == [target.id]
        assert len(knn_statements) == 1, (
            "the source filter drove adaptive KNN escalation instead of "
            "filtering one bounded candidate pool"
        )
        assert "memtomem_source_match" not in knn_statements[0]
        assert [result.rank for result in results] == [1]

    @pytest.mark.asyncio
    async def test_dense_still_caps_a_tagged_result_at_top_k(self, storage):
        """Lifting the SQL ``LIMIT`` for tagged searches must not widen the
        response: the cap moves after the filter, it does not disappear."""
        dim = storage._dimension
        chunks = []
        for i in range(6):
            chunk = _make_chunk(f"tagged {i}", source=f"t{i}.md", tags=("needle",))
            chunk.embedding = [0.1] * dim
            chunks.append(chunk)
        await storage.upsert_chunks(chunks)

        results = await storage.dense_search(
            [0.1] * dim, top_k=2, metadata_filter=SearchMetadataFilter(tags_any=("needle",))
        )

        assert len(results) == 2
        assert [result.rank for result in results] == [1, 2]


class TestStorageStartupClassification:
    @pytest.mark.parametrize(
        ("error", "stage", "reason", "retryable"),
        [
            (PermissionError("denied"), "parent", "storage_permission_denied", False),
            (RuntimeError("database is locked"), "journal", "storage_locked", True),
            (
                RuntimeError("unable to open database file"),
                "open",
                "storage_path_unavailable",
                False,
            ),
            (RuntimeError("boom"), "schema", "storage_unavailable", False),
        ],
    )
    def test_classifies_without_leaking_original_detail(self, error, stage, reason, retryable):
        classified = _classify_startup_error(error, stage)
        assert classified.reason_code == reason
        assert classified.stage == stage
        assert classified.retryable is retryable
        assert "boom" not in str(classified)


class TestChunkUniqueness:
    """Regression for #691: duplicate chunks within a single source.

    Real-world cause: ``mm web`` watcher + ``mm`` MCP / CLI indexing the same
    file from separate processes. Each process holds its own asyncio.Lock
    and SQLite is the only shared coordination point — so without a UNIQUE
    constraint plus INSERT OR IGNORE, both inserts succeed and produce
    rows that share (namespace, source_file, content_hash, start_line) but
    differ only in id. Once present, those rows survive subsequent
    re-indexing because the differ never sees their hash as "stale".
    """

    @pytest.mark.asyncio
    async def test_make_chunk_full_uuid_prefix_collision_seeds_both_rows(
        self, storage, monkeypatch
    ):
        """#2278: equal 32-bit prefixes must not collapse shared factory rows."""
        first_uuid = UUID("deadbeef-0000-4000-8000-000000000001")
        second_uuid = UUID("deadbeef-0000-4000-8000-000000000002")
        generated = iter((first_uuid, second_uuid))
        monkeypatch.setattr("helpers.uuid4", lambda: next(generated))

        first = _make_chunk("first body")
        second = _make_chunk("second body")

        assert first.content_hash == f"hash-{first_uuid.hex}"
        assert second.content_hash == f"hash-{second_uuid.hex}"
        assert first.content_hash != second.content_hash

        await storage.upsert_chunks([first, second])

        assert await storage.get_chunk(first.id) is not None
        assert await storage.get_chunk(second.id) is not None

    @staticmethod
    def _twin_chunks() -> tuple[Chunk, Chunk]:
        # ``content_hash`` is filled by ``Chunk.__post_init__`` from the
        # NFC-normalised content, so two chunks built from the same string
        # produce the same hash with different uuid4 ids — exactly the
        # shape the multi-process race produces in the wild.
        def _mk() -> Chunk:
            return Chunk(
                content="duplicate body",
                metadata=ChunkMetadata(
                    source_file=Path("/tmp/dup.md"),
                    start_line=10,
                    end_line=20,
                    namespace="default",
                ),
                embedding=[0.1] * 1024,
            )

        return _mk(), _mk()

    @pytest.mark.asyncio
    async def test_second_upsert_with_same_hash_is_silently_ignored(self, storage):
        a, b = self._twin_chunks()
        assert a.content_hash == b.content_hash
        assert a.id != b.id

        await storage.upsert_chunks([a])
        await storage.upsert_chunks([b])

        rows = (
            storage._get_db()
            .execute(
                "SELECT id FROM chunks WHERE content_hash=? AND source_file=? "
                "AND namespace=? AND start_line=?",
                (a.content_hash, norm_path(Path("/tmp/dup.md")), "default", 10),
            )
            .fetchall()
        )
        assert len(rows) == 1, (
            f"expected 1 row after dup upsert, got {len(rows)} — "
            f"UNIQUE(namespace, source_file, content_hash, start_line) "
            f"missing or INSERT not using OR IGNORE"
        )

    @pytest.mark.asyncio
    async def test_within_batch_dup_collapses_to_one_row(self, storage):
        # Same race shape, single ``upsert_chunks`` call: a ``new_chunks``
        # batch with two identical-hash entries (e.g. a chunker bug emitting
        # the same section twice within one run) must not produce two rows.
        a, b = self._twin_chunks()

        await storage.upsert_chunks([a, b])

        rows = (
            storage._get_db()
            .execute("SELECT id FROM chunks WHERE content_hash=?", (a.content_hash,))
            .fetchall()
        )
        assert len(rows) == 1


class TestTags:
    @pytest.mark.asyncio
    async def test_tag_counts(self, storage):
        c1 = _make_chunk(tags=("python", "debug"))
        c2 = _make_chunk(tags=("python", "web"))
        await storage.upsert_chunks([c1, c2])
        counts = await storage.get_tag_counts()
        tag_dict = dict(counts)
        assert tag_dict.get("python") == 2
        assert tag_dict.get("debug") == 1

    @pytest.mark.asyncio
    async def test_rename_tag(self, storage):
        chunk = _make_chunk(tags=("old_tag",))
        await storage.upsert_chunks([chunk])
        updated = await storage.rename_tag("old_tag", "new_tag")
        assert updated == 1
        counts = dict(await storage.get_tag_counts())
        assert "new_tag" in counts
        assert "old_tag" not in counts

    @pytest.mark.asyncio
    async def test_delete_tag(self, storage):
        chunk = _make_chunk(tags=("remove_me", "keep_me"))
        await storage.upsert_chunks([chunk])
        await storage.delete_tag("remove_me")
        counts = dict(await storage.get_tag_counts())
        assert "remove_me" not in counts
        assert "keep_me" in counts

    @pytest.mark.asyncio
    async def test_list_chunks_by_tag(self, storage):
        c1 = _make_chunk(content="a", tags=("python",))
        c2 = _make_chunk(content="b", tags=("python", "web"))
        c3 = _make_chunk(content="c", tags=("rust",))
        await storage.upsert_chunks([c1, c2, c3])
        rows = await storage.list_chunks_by_tag("python", limit=10)
        ids = {r.id for r in rows}
        assert ids == {c1.id, c2.id}
        assert all("python" in r.metadata.tags for r in rows)

    @pytest.mark.asyncio
    async def test_list_chunks_by_tag_respects_limit(self, storage):
        chunks = [_make_chunk(content=f"x{i}", tags=("shared",)) for i in range(5)]
        await storage.upsert_chunks(chunks)
        rows = await storage.list_chunks_by_tag("shared", limit=2)
        assert len(rows) == 2

    @pytest.mark.asyncio
    async def test_count_chunks_by_tag(self, storage):
        c1 = _make_chunk(content="a", tags=("python",))
        c2 = _make_chunk(content="b", tags=("python", "web"))
        c3 = _make_chunk(content="c", tags=("rust",))
        await storage.upsert_chunks([c1, c2, c3])
        assert await storage.count_chunks_by_tag("python") == 2
        assert await storage.count_chunks_by_tag("rust") == 1
        assert await storage.count_chunks_by_tag("absent") == 0

    @pytest.mark.asyncio
    async def test_list_chunks_by_tag_samples_globally_across_scopes(self, storage):
        # Regression (#688): the dry-run sample must draw from the same global
        # row set that count/apply use. It previously routed through
        # ``recall_chunks``, which appends the ADR-0011 scope fragment — with no
        # project context pinned that narrowed samples to ``scope='user'``, so a
        # tag living only on project-tier chunks previewed as "N affected, 0
        # samples" while the global rename/delete/merge still mutated all N rows.
        proj_root = Path("/tmp/proj-x")
        user_chunk = _make_chunk(content="u", tags=("curate",))
        base_local = _make_chunk(content="p1", source="p1.md", tags=("curate",))
        proj_local = dataclasses.replace(
            base_local,
            metadata=dataclasses.replace(
                base_local.metadata, scope="project_local", project_root=proj_root
            ),
        )
        base_shared = _make_chunk(content="p2", source="p2.md", tags=("curate",))
        proj_shared = dataclasses.replace(
            base_shared,
            metadata=dataclasses.replace(
                base_shared.metadata, scope="project_shared", project_root=proj_root
            ),
        )
        await storage.upsert_chunks([user_chunk, proj_local, proj_shared])

        count = await storage.count_chunks_by_tag("curate")
        sample = await storage.list_chunks_by_tag("curate", limit=10)
        sample_ids = {c.id for c in sample}

        # Sample membership must match the global count — no scope narrowing.
        assert count == 3
        assert len(sample) == count
        # The project-tier rows the global apply would mutate must show up in
        # the preview; these are exactly the rows the old user-only sample
        # dropped, leaving a destructive op with a misleadingly empty preview.
        assert {user_chunk.id, proj_local.id, proj_shared.id} == sample_ids

    @pytest.mark.asyncio
    async def test_merge_tags(self, storage):
        c1 = _make_chunk(content="a", tags=("py", "code"))
        c2 = _make_chunk(content="b", tags=("python3",))
        c3 = _make_chunk(content="c", tags=("py", "python3"))  # collapses
        c4 = _make_chunk(content="d", tags=("rust",))  # untouched
        await storage.upsert_chunks([c1, c2, c3, c4])
        affected = await storage.merge_tags(["py", "python3"], "python")
        assert affected == 3
        # Reload and verify
        r1 = await storage.get_chunk(c1.id)
        r2 = await storage.get_chunk(c2.id)
        r3 = await storage.get_chunk(c3.id)
        r4 = await storage.get_chunk(c4.id)
        assert r1 is not None and set(r1.metadata.tags) == {"code", "python"}
        assert r2 is not None and set(r2.metadata.tags) == {"python"}
        # collapse: both source tags + dedup → single "python"
        assert r3 is not None and set(r3.metadata.tags) == {"python"}
        assert r4 is not None and set(r4.metadata.tags) == {"rust"}

    @pytest.mark.asyncio
    async def test_merge_tags_target_in_sources_is_noop_for_target(self, storage):
        c1 = _make_chunk(content="a", tags=("py", "python"))
        await storage.upsert_chunks([c1])
        # target appearing in sources is treated as "leave target alone"
        affected = await storage.merge_tags(["py", "python"], "python")
        assert affected == 1
        r1 = await storage.get_chunk(c1.id)
        assert r1 is not None and set(r1.metadata.tags) == {"python"}

    @pytest.mark.asyncio
    async def test_merge_tags_empty_sources_no_writes(self, storage):
        c1 = _make_chunk(content="a", tags=("py",))
        await storage.upsert_chunks([c1])
        assert await storage.merge_tags([], "python") == 0
        assert await storage.merge_tags(["python"], "python") == 0
        r1 = await storage.get_chunk(c1.id)
        assert r1 is not None and set(r1.metadata.tags) == {"py"}

    @staticmethod
    def _force_old_updated_at(storage, chunk_id, iso="2026-01-01T00:00:00+00:00"):
        """Pin a chunk's updated_at to a known-old value via direct SQL.

        Avoids the asyncio.sleep-1-second hack the isoformat(timespec="seconds")
        precision would otherwise force on the test.
        """
        db = storage._get_db()
        db.execute("UPDATE chunks SET updated_at = ? WHERE id = ?", (iso, str(chunk_id)))
        db.commit()

    @pytest.mark.asyncio
    async def test_rename_tag_bumps_updated_at_symmetric(self, storage):
        """Symmetric pin: positive (renamed chunk's ``updated_at`` moves
        forward) + negative (untouched chunk's ``updated_at`` stays put).

        ``decay.py`` reads ``updated_at`` for age, so the bump is what
        propagates the rename to decay scoring downstream. A negative-only
        assertion would false-pass against a no-op implementation; both
        halves are required (feedback_pin_invert_symmetric_assertion).
        """
        renamed = _make_chunk(content="a", tags=("old_tag",))
        untouched = _make_chunk(content="b", tags=("other",))
        await storage.upsert_chunks([renamed, untouched])
        self._force_old_updated_at(storage, renamed.id)
        self._force_old_updated_at(storage, untouched.id)

        before_renamed = await storage.get_chunk(renamed.id)
        before_untouched = await storage.get_chunk(untouched.id)
        assert before_renamed is not None and before_untouched is not None

        affected = await storage.rename_tag("old_tag", "new_tag")
        assert affected == 1

        after_renamed = await storage.get_chunk(renamed.id)
        after_untouched = await storage.get_chunk(untouched.id)
        assert after_renamed is not None and after_untouched is not None

        # Positive: renamed chunk's updated_at moved forward
        assert after_renamed.updated_at > before_renamed.updated_at
        # Negative: untouched chunk stayed anchored
        assert after_untouched.updated_at == before_untouched.updated_at

    @pytest.mark.asyncio
    async def test_delete_tag_bumps_updated_at_symmetric(self, storage):
        deleted = _make_chunk(content="a", tags=("remove_me", "keep"))
        untouched = _make_chunk(content="b", tags=("other",))
        await storage.upsert_chunks([deleted, untouched])
        self._force_old_updated_at(storage, deleted.id)
        self._force_old_updated_at(storage, untouched.id)

        before_deleted = await storage.get_chunk(deleted.id)
        before_untouched = await storage.get_chunk(untouched.id)
        assert before_deleted is not None and before_untouched is not None

        await storage.delete_tag("remove_me")

        after_deleted = await storage.get_chunk(deleted.id)
        after_untouched = await storage.get_chunk(untouched.id)
        assert after_deleted is not None and after_untouched is not None

        assert after_deleted.updated_at > before_deleted.updated_at
        assert after_untouched.updated_at == before_untouched.updated_at

    @pytest.mark.asyncio
    async def test_merge_tags_bumps_updated_at_symmetric(self, storage):
        merged = _make_chunk(content="a", tags=("py",))
        collapsed = _make_chunk(content="b", tags=("py", "python"))
        untouched = _make_chunk(content="c", tags=("rust",))
        await storage.upsert_chunks([merged, collapsed, untouched])
        for c in (merged, collapsed, untouched):
            self._force_old_updated_at(storage, c.id)

        before_merged = await storage.get_chunk(merged.id)
        before_collapsed = await storage.get_chunk(collapsed.id)
        before_untouched = await storage.get_chunk(untouched.id)
        assert before_merged and before_collapsed and before_untouched

        affected = await storage.merge_tags(["py"], "python")
        assert affected == 2

        after_merged = await storage.get_chunk(merged.id)
        after_collapsed = await storage.get_chunk(collapsed.id)
        after_untouched = await storage.get_chunk(untouched.id)
        assert after_merged and after_collapsed and after_untouched

        assert after_merged.updated_at > before_merged.updated_at
        assert after_collapsed.updated_at > before_collapsed.updated_at
        assert after_untouched.updated_at == before_untouched.updated_at


class TestAccess:
    @pytest.mark.asyncio
    async def test_increment_and_get(self, storage):
        chunk = _make_chunk()
        await storage.upsert_chunks([chunk])
        await storage.increment_access([chunk.id])
        await storage.increment_access([chunk.id])
        counts = await storage.get_access_counts([chunk.id])
        assert counts[str(chunk.id)] == 2

    @pytest.mark.asyncio
    async def test_empty_access_counts(self, storage):
        counts = await storage.get_access_counts([])
        assert counts == {}


class TestRelations:
    @pytest.mark.asyncio
    async def test_add_and_get_related(self, storage):
        c1, c2 = _make_chunk(), _make_chunk()
        await storage.upsert_chunks([c1, c2])
        await storage.add_relation(c1.id, c2.id, "related")
        related = await storage.get_related(c1.id)
        assert len(related) == 1
        assert related[0][0] == c2.id

    @pytest.mark.asyncio
    async def test_bidirectional(self, storage):
        c1, c2 = _make_chunk(), _make_chunk()
        await storage.upsert_chunks([c1, c2])
        await storage.add_relation(c1.id, c2.id)
        # Query from either direction
        assert len(await storage.get_related(c1.id)) == 1
        assert len(await storage.get_related(c2.id)) == 1

    @pytest.mark.asyncio
    async def test_delete_relation(self, storage):
        c1, c2 = _make_chunk(), _make_chunk()
        await storage.upsert_chunks([c1, c2])
        await storage.add_relation(c1.id, c2.id)
        removed = await storage.delete_relation(c1.id, c2.id)
        assert removed is True
        assert len(await storage.get_related(c1.id)) == 0


@pytest.mark.usefixtures("folds_unicode_forms")
class TestNormPathUnicode:
    """Regression for #235: ``norm_path`` must collapse NFD and NFC into one form.

    That is the macOS keying, forced on here so every platform checks it. Where
    the filesystem keeps the forms apart they stay apart — see
    ``test_unicode_form_keys.py`` (#2544).
    """

    def test_nfd_and_nfc_korean_paths_compare_equal(self, tmp_path):
        nfd_path = tmp_path / unicodedata.normalize("NFD", "내 드라이브") / "file.md"
        nfc_path = tmp_path / unicodedata.normalize("NFC", "내 드라이브") / "file.md"
        # Sanity: the raw Path strings differ before normalization, so the
        # equality below actually depends on the NFC step inside norm_path.
        assert str(nfd_path) != str(nfc_path)
        assert norm_path(nfd_path) == norm_path(nfc_path)

    def test_norm_path_output_is_nfc(self, tmp_path):
        nfd_path = tmp_path / unicodedata.normalize("NFD", "내 드라이브") / "file.md"
        result = norm_path(nfd_path)
        assert result == unicodedata.normalize("NFC", result)

    def test_norm_path_osError_fallback_still_normalizes(self, monkeypatch):
        # If ``Path.resolve`` raises, ``norm_path`` falls back to the input
        # string — it must still NFC-normalize that fallback. Comparison goes
        # through ``as_posix()`` so the assertion is portable: norm_path uses
        # ``str(p)`` on fallback which is platform-separator-dependent
        # (backslash on Windows), but the NFC property under test is not.
        nfd = unicodedata.normalize("NFD", "/tmp/내 드라이브/file.md")

        def _boom(self, strict=False):
            raise OSError("boom")

        monkeypatch.setattr(Path, "resolve", _boom)

        out = norm_path(Path(nfd))
        assert Path(out).as_posix() == unicodedata.normalize("NFC", nfd)
