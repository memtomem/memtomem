"""Tests for the Stage-7b entity-match boost."""

from pathlib import Path
from uuid import uuid4

import pytest
from memtomem.models import Chunk, ChunkMetadata, SearchResult
from memtomem.search.entity_boost import (
    _MAX_QUERY_ENTITIES,
    apply_entity_boost,
    entity_boost_factor,
    extract_query_entities,
)

_DEFAULT_TYPES = ["technology", "person", "date"]


def _make_result(score, chunk_id=None):
    cid = chunk_id or uuid4()
    chunk = Chunk(
        content="test",
        metadata=ChunkMetadata(source_file=Path("/tmp/test.md")),
        id=cid,
        embedding=[],
    )
    return SearchResult(chunk=chunk, score=score, rank=1, source="test")


class TestEntityBoostFactor:
    def test_no_match(self):
        assert entity_boost_factor(0, 3) == 1.0

    def test_full_coverage(self):
        assert entity_boost_factor(3, 3, max_boost=1.5) == pytest.approx(1.5)

    def test_half_coverage_is_midpoint(self):
        assert entity_boost_factor(1, 2, max_boost=1.5) == pytest.approx(1.25)

    def test_monotonic_in_matches(self):
        factors = [entity_boost_factor(m, 4, max_boost=2.0) for m in range(5)]
        assert factors == sorted(factors)
        assert factors[0] == 1.0
        assert factors[-1] == pytest.approx(2.0)

    def test_zero_total_is_inert(self):
        # No query entities -> no signal. The stage skips, but the scalar must
        # still be safe on its own.
        assert entity_boost_factor(0, 0) == 1.0
        assert entity_boost_factor(3, 0) == 1.0

    def test_matches_clamped_to_total(self):
        assert entity_boost_factor(9, 2, max_boost=1.5) == pytest.approx(1.5)

    def test_degenerate_max_boost(self):
        assert entity_boost_factor(2, 2, max_boost=1.0) == pytest.approx(1.0)


class TestExtractQueryEntities:
    def test_known_technology(self):
        assert extract_query_entities("how to use sqlite here", _DEFAULT_TYPES) == [
            ("technology", "sqlite")
        ]

    def test_technology_needs_word_boundary(self):
        # "git" inside "digit" would be a phantom third of the coverage
        # denominator. The extractor's known-tech scan and the query-side
        # re-check both require a whole word.
        assert extract_query_entities("digit parsing", ["technology"]) == []
        assert extract_query_entities("git rebase", ["technology"]) == [("technology", "git")]

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("sqlite를 쓰는 법", "sqlite"),
            ("redis에서 캐시", "redis"),
            ("postgresql의 인덱스", "postgresql"),
            ("dockerで動かす", "docker"),
            ("用python写", "python"),
        ],
    )
    def test_technology_next_to_a_cjk_character_is_a_whole_word(self, query, expected):
        # A Hangul particle or a kana/hanzi neighbour is not part of the Latin
        # term. Plain Unicode ``\w`` treated it as one and dropped the entity.
        assert extract_query_entities(query, ["technology"]) == [("technology", expected)]

    @pytest.mark.parametrize(
        ("query", "rejected"),
        [
            ("digit parsing", "git"),
            ("sqlite_vec setup", "sqlite"),
            ("github로 푸시", "git"),  # Hangul after "github" does not free "git"
            ("resté ici", "rest"),  # accented Latin letters are part of the word
            ("ragù alla", "rag"),
            ("gité", "git"),
            ("git١", "git"),  # a non-ASCII digit is still a word character
        ],
    )
    def test_technology_inside_a_longer_word_is_rejected(self, query, rejected):
        keys = extract_query_entities(query, ["technology"])
        assert ("technology", rejected) not in keys

    def test_values_are_lowercased(self):
        keys = extract_query_entities("SQLite migration", ["technology"])
        assert keys == [("technology", "sqlite")]

    def test_person_mention(self):
        assert ("person", "@alice") in extract_query_entities("ping @alice", _DEFAULT_TYPES)

    def test_iso_date(self):
        assert ("date", "2026-08-17") in extract_query_entities("notes 2026-08-17", _DEFAULT_TYPES)

    def test_restricted_types_are_honored(self):
        keys = extract_query_entities("sqlite notes from @alice", ["person"])
        assert keys == [("person", "@alice")]

    def test_deduplicates(self):
        keys = extract_query_entities("sqlite and sqlite again", ["technology"])
        assert keys == [("technology", "sqlite")]

    def test_deterministic_and_capped(self):
        query = " ".join(f"@user{i}" for i in range(_MAX_QUERY_ENTITIES + 4))
        first = extract_query_entities(query, ["person"])
        assert len(first) == _MAX_QUERY_ENTITIES
        # Same query -> same keys, in the same order (cached/replayed searches
        # must reproduce the boost exactly).
        assert extract_query_entities(query, ["person"]) == first
        # Cap keeps the earliest query terms.
        assert first[0] == ("person", "@user0")

    def test_empty_inputs(self):
        assert extract_query_entities("", _DEFAULT_TYPES) == []
        assert extract_query_entities("sqlite", []) == []


class TestApplyEntityBoost:
    def test_reorders_by_coverage(self):
        r1 = _make_result(0.50)
        r2 = _make_result(0.40)
        matches = {str(r2.chunk.id): {("technology", "sqlite"), ("person", "@alice")}}
        boosted = apply_entity_boost([r1, r2], matches, 2, max_boost=1.5)
        assert boosted[0].chunk.id == r2.chunk.id
        assert boosted[0].score == pytest.approx(0.40 * 1.5)

    def test_unmatched_chunks_keep_score(self):
        r = _make_result(0.5)
        boosted = apply_entity_boost([r], {}, 2)
        assert boosted[0].score == pytest.approx(0.5)

    def test_partial_coverage(self):
        r = _make_result(0.5)
        matches = {str(r.chunk.id): {("technology", "sqlite")}}
        boosted = apply_entity_boost([r], matches, 2, max_boost=1.5)
        assert boosted[0].score == pytest.approx(0.5 * 1.25)

    def test_ranks_renumbered(self):
        r1, r2, r3 = _make_result(0.3), _make_result(0.2), _make_result(0.1)
        matches = {str(r3.chunk.id): {("technology", "sqlite")}}
        boosted = apply_entity_boost([r1, r2, r3], matches, 1, max_boost=2.0)
        assert [b.rank for b in boosted] == [1, 2, 3]
        assert boosted[0].chunk.id == r1.chunk.id  # 0.3 still beats 0.1 * 2.0

    def test_never_penalizes(self):
        # Sparse coverage is the norm (rows exist only for scanned chunks), so
        # an unmatched chunk must be untouched, not demoted.
        rs = [_make_result(0.5), _make_result(0.4)]
        boosted = apply_entity_boost(rs, {}, 3)
        assert [b.score for b in boosted] == pytest.approx([0.5, 0.4])

    def test_empty_results(self):
        assert apply_entity_boost([], {}, 2) == []

    def test_zero_query_entities_passthrough(self):
        r = _make_result(0.5)
        out = apply_entity_boost([r], {str(r.chunk.id): {("technology", "x")}}, 0)
        assert out[0].score == pytest.approx(0.5)


class TestNegativeScoreBoost:
    """A boost must never demote — including on the rerank scale, where local
    cross-encoders emit raw logits that are routinely negative."""

    def test_scalar_moves_negative_scores_up(self):
        from memtomem.search.access import boosted_score

        assert boosted_score(-0.3, 1.5) == pytest.approx(-0.2)
        assert boosted_score(0.3, 1.5) == pytest.approx(0.45)
        assert boosted_score(0.0, 1.5) == pytest.approx(0.0)
        assert boosted_score(-0.3, 1.0) == pytest.approx(-0.3)  # no-op factor

    def test_stronger_factor_never_lowers_the_score(self):
        from memtomem.search.access import boosted_score

        for score in (-2.0, -0.3, 0.0, 0.3, 2.0):
            weak, strong = boosted_score(score, 1.2), boosted_score(score, 2.0)
            assert strong >= weak >= score

    def test_matched_result_outranks_unmatched_on_negative_scale(self):
        matched = _make_result(-0.30)
        unmatched = _make_result(-0.90)
        boosted = apply_entity_boost(
            [matched, unmatched],
            {str(matched.chunk.id): {("technology", "sqlite")}},
            1,
            max_boost=1.5,
        )
        assert boosted[0].chunk.id == matched.chunk.id
        assert boosted[0].score == pytest.approx(-0.2)
        assert boosted[1].score == pytest.approx(-0.9)

    def test_sibling_boosts_share_the_contract(self):
        from memtomem.search.access import apply_access_boost
        from memtomem.search.importance import apply_importance_boost

        hi, lo = _make_result(-0.3), _make_result(-0.9)
        for boosted in (
            apply_access_boost([hi, lo], {str(hi.chunk.id): 100}),
            apply_importance_boost([hi, lo], {str(hi.chunk.id): 1.0}),
        ):
            assert boosted[0].chunk.id == hi.chunk.id
            assert boosted[0].score > hi.score


class TestFoldingContract:
    """One folding contract across matching, query keys, and fingerprints.

    Comparison happens in SQLite (``NOCASE`` / ``lower()``), which folds ASCII
    only. A Python-side ``str.lower()`` would fold more, and every place that
    disagrees with SQLite either misses a match or claims two differently-
    ranking indexes are equivalent.
    """

    def test_folds_ascii(self):
        from memtomem.tools.entity_extraction import fold_entity_value

        assert fold_entity_value("SQLite") == "sqlite"
        assert fold_entity_value("GIT") == "git"

    def test_leaves_non_ascii_case_alone(self):
        from memtomem.tools.entity_extraction import fold_entity_value

        # SQLite would not fold these either — agreeing with it is the point.
        assert fold_entity_value("Éclair") != fold_entity_value("éclair")
        assert fold_entity_value("Éclair") == "Éclair"

    def test_non_cased_scripts_pass_through(self):
        from memtomem.tools.entity_extraction import fold_entity_value

        assert fold_entity_value("한글") == "한글"

    def test_query_keys_use_the_same_fold(self):
        assert extract_query_entities("SQLite migration", ["technology"]) == [
            ("technology", "sqlite")
        ]

    def test_matches_sqlite_nocase(self):
        import sqlite3

        from memtomem.tools.entity_extraction import fold_entity_value

        db = sqlite3.connect(":memory:")
        for a, b in (("SQLite", "sqlite"), ("Éclair", "éclair"), ("GIT", "git")):
            sql_equal = bool(db.execute("SELECT ? = ? COLLATE NOCASE", (a, b)).fetchone()[0])
            assert (fold_entity_value(a) == fold_entity_value(b)) is sql_equal
        db.close()


class TestBoostConfigGuards:
    def test_non_finite_max_boost_rejected_on_every_boost_stage(self):
        from memtomem.config import AccessConfig, EntityBoostConfig, ImportanceConfig

        # NaN slips past a bare `v < 1.0` and would multiply into every score.
        for cls in (EntityBoostConfig, AccessConfig, ImportanceConfig):
            for bad in (float("nan"), float("inf"), float("-inf")):
                with pytest.raises(ValueError, match="finite"):
                    cls(max_boost=bad)
            assert cls(max_boost=2.0).max_boost == 2.0
        for bad in (float("nan"), float("inf"), float("-inf")):
            with pytest.raises(ValueError, match="finite"):
                EntityBoostConfig(symbol_max_boost=bad)
        with pytest.raises(ValueError, match=">= 1.0"):
            EntityBoostConfig(symbol_max_boost=0.95)

    def test_query_entity_types_canonicalized(self):
        from memtomem.config import EntityBoostConfig

        # Extraction consumes these as a set, so order and repeats cannot change
        # retrieval — and must not change the profile fingerprint either.
        assert EntityBoostConfig(
            query_entity_types=["person", "date", "person"]
        ).query_entity_types == ["date", "person"]

    def test_reordered_types_share_a_profile_fingerprint(self):
        from memtomem.config import EntityBoostConfig, Mem2MemConfig
        from memtomem.quality.fingerprints import profile_fingerprint

        a, b = Mem2MemConfig(), Mem2MemConfig()
        a.entity_boost = EntityBoostConfig(enabled=True, query_entity_types=["person", "date"])
        b.entity_boost = EntityBoostConfig(enabled=True, query_entity_types=["date", "person"])
        assert profile_fingerprint(a)[0] == profile_fingerprint(b)[0]

    def test_a_different_type_set_is_still_drift(self):
        from memtomem.config import EntityBoostConfig, Mem2MemConfig
        from memtomem.quality.fingerprints import profile_fingerprint

        a, b = Mem2MemConfig(), Mem2MemConfig()
        a.entity_boost = EntityBoostConfig(enabled=True, query_entity_types=["person", "date"])
        b.entity_boost = EntityBoostConfig(enabled=True, query_entity_types=["person"])
        assert profile_fingerprint(a)[0] != profile_fingerprint(b)[0]


class TestDedupeUsesTheStorageFold:
    """Extraction dedupe must fold exactly as the storage comparison does.

    A Unicode ``str.lower()`` dedupe collapses values SQLite keeps distinct, so
    one of a query's real entities silently vanishes from the key set — and on
    the index side a storable row is dropped.
    """

    def test_accented_variants_survive_as_distinct_keys(self):
        keys = extract_query_entities('"Éclair" and "éclair" both', ["concept"])
        values = [v for _, v in keys]
        assert "Éclair" in values and "éclair" in values

    def test_ascii_variants_still_collapse(self):
        # SQLite matches these, so keeping both would double-count coverage.
        keys = extract_query_entities('"Recipe" and "recipe" both', ["concept"])
        assert keys == [("concept", "recipe")]

    def test_extractor_keeps_both_for_the_index_side(self):
        from memtomem.tools.entity_extraction import extract_entities

        values = {e.entity_value for e in extract_entities('"Éclair" x "éclair"', ["concept"])}
        assert values == {"Éclair", "éclair"}


class TestExtractQueryCodeSymbols:
    @pytest.mark.parametrize(
        "query",
        [
            "How to fix memory leak in production",
            "fix memory (RAM) leak in production",
            "meeting notes (2026) about budget",
            "list the file(s) and error(s)",
            "check option(a) and item(1)",
        ],
    )
    def test_plain_prose_yields_no_code_symbols(self, query):
        from memtomem.search.entity_boost import extract_query_code_symbols

        assert extract_query_code_symbols(query) == []

    def test_compound_identifiers_extracted(self):
        from memtomem.search.entity_boost import extract_query_code_symbols

        got = extract_query_code_symbols(
            "Where do SearchPipeline, apply_score_decay, _check_symbol, and HTMLHeaderParser run?"
        )
        assert got == [
            "searchpipeline",
            "apply_score_decay",
            "_check_symbol",
            "htmlheaderparser",
        ]

    def test_double_colon_backtick_call_and_dotted_member_forms(self):
        from memtomem.search.entity_boost import extract_query_code_symbols

        assert extract_query_code_symbols("tests/t.py::TestSuite::test_case") == [
            "testsuite",
            "test_case",
        ]
        assert extract_query_code_symbols("`code_refs.py::CodeVerifier`") == ["codeverifier"]
        assert extract_query_code_symbols("`test_refs.py::TestA::test_b[case_one]`") == [
            "testa",
            "test_b",
        ]
        assert extract_query_code_symbols("`pipeline.py#L10` and `pipeline.py#L10-L20`") == []
        assert extract_query_code_symbols("`pipeline.py:10:5`") == []
        assert extract_query_code_symbols("why does `retry` fail in `src/client.py`") == ["retry"]
        assert extract_query_code_symbols("call retry() or CodeVerifier.check") == [
            "retry",
            "codeverifier",
            "check",
        ]

    @pytest.mark.parametrize(
        "query",
        [
            "see code_refs.py and https://example.com/foo_bar/SearchPipeline",
            "src/tools/code_refs.py",
            "code_refs.py를 설명해줘",
            r"src\search\entity_boost.py",
            "@src/tools/code_refs.py:12",
            "~/work/code_refs.py#L10",
            "file:src/tools/code_refs.py",
            "**src/tools/code_refs.py**",
        ],
    )
    def test_ignores_file_names_and_urls(self, query):
        from memtomem.search.entity_boost import extract_query_code_symbols

        assert extract_query_code_symbols(query) == []

    def test_deterministic_deduplicated_and_capped(self):
        from memtomem.search.entity_boost import extract_query_code_symbols

        query = " ".join(f"func_sym_{i} func_sym_{i}" for i in range(_MAX_QUERY_ENTITIES + 5))
        got = extract_query_code_symbols(query)
        assert len(got) == _MAX_QUERY_ENTITIES
        assert got[0] == "func_sym_0"
        assert extract_query_code_symbols(query) == got

    def test_long_single_token_with_and_without_double_colon_stays_linear(self):
        import time
        from memtomem.search.entity_boost import extract_query_code_symbols

        assert extract_query_code_symbols("serde-json::Value") == ["value"]
        assert extract_query_code_symbols("src/Foo::bar") == ["bar"]
        assert extract_query_code_symbols("where is my-crate::run used") == ["run"]

        t0 = time.perf_counter()
        assert extract_query_code_symbols("a" * 10_000) == []
        assert extract_query_code_symbols("a" * 10_000 + " MyMod::target_sym") == [
            "mymod",
            "target_sym",
        ]
        assert extract_query_code_symbols("a" * 10_000 + " serde-json::Value") == ["value"]
        assert (time.perf_counter() - t0) < 0.05

    def test_malformed_overlap_metadata_degrades_safely_in_symbol_boost(self):
        from dataclasses import replace
        from pathlib import Path
        from memtomem.models import Chunk, ChunkMetadata, ChunkType, SearchResult
        from memtomem.search.entity_boost import apply_symbol_boost

        base_chunk = Chunk(
            content="def compute_budget() -> int:\n    return 42\n",
            metadata=ChunkMetadata(
                source_file=Path("/repo/src/budget.py"),
                chunk_type=ChunkType.PYTHON_FUNCTION,
                language="python",
            ),
        )
        for bad_before, bad_after in (("bad", 0), (0, "bad"), (3.5, 2.5), (True, -4), (None, None)):
            corrupt_chunk = replace(
                base_chunk,
                metadata=replace(
                    base_chunk.metadata,
                    overlap_before=bad_before,  # type: ignore[arg-type]
                    overlap_after=bad_after,  # type: ignore[arg-type]
                ),
            )
            res = SearchResult(chunk=corrupt_chunk, score=0.5, rank=1, source="bm25")
            boosted = apply_symbol_boost([res], ["compute_budget"], max_boost=1.35)
            assert len(boosted) == 1
            assert boosted[0].score > 0.5


class TestApplySymbolBoost:
    def _code_result(
        self,
        score: float,
        content: str,
        *,
        path: str = "/repo/src/decay.py",
        hierarchy: tuple[str, ...] = ("decay",),
        chunk_type=None,
        retrieval_context: str = "",
        via_session_summary: bool = False,
        raw_score: float | None = None,
    ) -> SearchResult:
        from memtomem.models import ChunkType

        ct = chunk_type or ChunkType.PYTHON_FUNCTION
        chunk = Chunk(
            content=content,
            metadata=ChunkMetadata(
                source_file=Path(path),
                heading_hierarchy=hierarchy,
                chunk_type=ct,
                retrieval_context=retrieval_context,
            ),
            id=uuid4(),
            embedding=[],
        )
        return SearchResult(
            chunk=chunk,
            score=score,
            rank=1,
            source="bm25",
            via_session_summary=via_session_summary,
            raw_score=raw_score,
        )

    def test_definition_beats_reference_and_prose_stays_unpenalized(self):
        from memtomem.models import ChunkType
        from memtomem.search.entity_boost import apply_symbol_boost

        prose = self._code_result(
            0.55,
            "Remember to revisit apply_score_decay next quarter.",
            path="/notes/todo.md",
            hierarchy=("# Todo",),
            chunk_type=ChunkType.MARKDOWN_SECTION,
        )
        caller = self._code_result(
            0.52,
            "def run():\n    return apply_score_decay(items)\n",
            path="/repo/src/pipeline.py",
            hierarchy=("pipeline", "run"),
            chunk_type=ChunkType.PYTHON_FUNCTION,
        )
        defn = self._code_result(
            0.48,
            "def apply_score_decay(results):\n    return results\n",
            path="/repo/src/decay.py",
            hierarchy=("decay", "apply_score_decay"),
            chunk_type=ChunkType.PYTHON_FUNCTION,
            via_session_summary=True,
            raw_score=0.48,
        )

        out = apply_symbol_boost([prose, caller, defn], ["apply_score_decay"], max_boost=1.4)
        assert [r.chunk.id for r in out] == [defn.chunk.id, caller.chunk.id, prose.chunk.id]
        assert out[0].score == pytest.approx(0.48 * 1.4)
        assert out[1].score == pytest.approx(0.52 * 1.2)
        assert out[2].score == pytest.approx(0.55)  # never penalized
        assert out[0].via_session_summary is True
        assert out[0].raw_score == pytest.approx(0.48)

    def test_markdown_fenced_code_is_boosted_while_negative_logits_move_up(self):
        from memtomem.models import ChunkType
        from memtomem.search.entity_boost import apply_symbol_boost

        fenced = self._code_result(
            -0.36,
            "Usage:\n\n```python\ndef retry_request():\n    pass\n```",
            path="/notes/guide.md",
            hierarchy=("# Guide",),
            chunk_type=ChunkType.MARKDOWN_SECTION,
        )
        plain = self._code_result(
            -0.30,
            "Plain prose mentioning retry_request without any code fence.",
            path="/notes/prose.md",
            hierarchy=("# Notes",),
            chunk_type=ChunkType.MARKDOWN_SECTION,
        )

        out = apply_symbol_boost([plain, fenced], ["retry_request"], max_boost=1.5)
        assert out[0].chunk.id == fenced.chunk.id
        assert out[0].score == pytest.approx(-0.36 / 1.5)
        assert out[1].score == pytest.approx(-0.30)

    def test_enriched_markdown_fence_reference_stays_half_weight_below_declaration(self):
        from memtomem.chunking.markdown import MarkdownChunker
        from memtomem.config import IndexingConfig
        from memtomem.search.entity_boost import apply_symbol_boost

        cfg = IndexingConfig(enrich_markdown_code_fences=True)
        chunker = MarkdownChunker(cfg)
        (ref_chunk,) = chunker.chunk_file(
            Path("/notes/caller.md"),
            "# Usage\n\n```py\noutcome = retry_request()\n```\n",
        )
        (def_chunk,) = chunker.chunk_file(
            Path("/notes/defn.md"),
            "# Implementation\n\n```py\ndef retry_request():\n    return True\n```\n",
        )
        assert "Identifiers: retry_request" in ref_chunk.metadata.retrieval_context
        assert "Symbols: retry_request" in def_chunk.metadata.retrieval_context

        r_ref = SearchResult(chunk=ref_chunk, score=0.50, rank=1, source="bm25")
        r_def = SearchResult(chunk=def_chunk, score=0.45, rank=2, source="bm25")

        out = apply_symbol_boost([r_ref, r_def], ["retry_request"], max_boost=1.4)
        # Definition gets 1.4x (0.45 * 1.4 = 0.63); reference gets 1.2x (0.50 * 1.2 = 0.60).
        assert [r.chunk.id for r in out] == [def_chunk.id, ref_chunk.id]
        assert out[0].score == pytest.approx(0.45 * 1.4)
        assert out[1].score == pytest.approx(0.50 * 1.2)

    def test_entity_and_symbol_boost_both_preserve_result_metadata(self):
        from memtomem.models import ChunkType
        from memtomem.search.entity_boost import apply_symbol_boost

        r = self._code_result(
            0.40,
            "def retry_sqlite():\n    pass\n",
            path="/repo/src/db.py",
            hierarchy=("db", "retry_sqlite"),
            chunk_type=ChunkType.PYTHON_FUNCTION,
            via_session_summary=True,
            raw_score=0.12,
        )
        after_entity = apply_entity_boost(
            [r],
            {str(r.chunk.id): {("technology", "sqlite")}},
            1,
            max_boost=1.5,
        )
        after_both = apply_symbol_boost(after_entity, ["retry_sqlite"], max_boost=1.2)
        assert after_both[0].via_session_summary is True
        assert after_both[0].raw_score == pytest.approx(0.12)
        assert after_both[0].score == pytest.approx(0.40 * 1.5 * 1.2)


class TestScoreDecayCodeExemption:
    def test_exempt_code_chunks_keeps_code_unattenuated_while_decaying_prose(self):
        from datetime import datetime, timedelta, timezone

        from memtomem.models import ChunkType
        from memtomem.search.decay import apply_score_decay

        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        old = now - timedelta(days=90)

        code_chunk = Chunk(
            content="def retry():\n    pass\n",
            metadata=ChunkMetadata(
                source_file=Path("/repo/src/client.py"),
                chunk_type=ChunkType.PYTHON_FUNCTION,
            ),
            created_at=old,
            updated_at=old,
        )
        prose_chunk = Chunk(
            content="Old meeting note about retry.",
            metadata=ChunkMetadata(
                source_file=Path("/notes/meeting.md"),
                chunk_type=ChunkType.MARKDOWN_SECTION,
            ),
            created_at=old,
            updated_at=old,
        )
        r_prose = SearchResult(chunk=prose_chunk, score=0.80, rank=1, source="bm25")
        r_code = SearchResult(
            chunk=code_chunk,
            score=0.50,
            rank=2,
            source="bm25",
            via_session_summary=True,
        )

        default_out = apply_score_decay(
            [r_prose, r_code], half_life_days=30.0, now=now, exempt_code_chunks=False
        )
        assert default_out[0].chunk.id == prose_chunk.id
        assert default_out[1].score == pytest.approx(0.50 * 0.125)

        exempt_out = apply_score_decay(
            [r_prose, r_code], half_life_days=30.0, now=now, exempt_code_chunks=True
        )
        assert [r.chunk.id for r in exempt_out] == [code_chunk.id, prose_chunk.id]
        assert exempt_out[0].score == pytest.approx(0.50)
        assert exempt_out[0].via_session_summary is True
        assert exempt_out[1].score == pytest.approx(0.80 * 0.125)
