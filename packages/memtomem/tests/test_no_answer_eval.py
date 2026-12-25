"""Checks for the no-answer score evaluation that run without model weights."""

import asyncio
import json
import unicodedata
import zlib
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from memtomem.search.pipeline import RetrievalStats

ROOT = Path(__file__).resolve().parents[3]
CORPUS = ROOT / "packages/memtomem/tests/fixtures/corpus_v2"
TOPICS = ("caching", "cost_optimization", "k8s", "observability", "postgres", "security")
# Holdout queries for which no tagged chunk is left once their topic's files are gone.
NOTHING_LEFT = {
    "en": "direct-01 direct-08 direct-09 paraphrase-01 paraphrase-02 paraphrase-03 paraphrase-06 "
    "paraphrase-09 underspecified-01 underspecified-03 underspecified-08 underspecified-10",
    "ko": "direct-01 direct-05 direct-10 paraphrase-01 paraphrase-02 paraphrase-03 paraphrase-05 "
    "paraphrase-06 paraphrase-09 underspecified-01 underspecified-03 underspecified-05 "
    "underspecified-09",
}


@pytest.fixture
def evaluation(monkeypatch):
    monkeypatch.chdir(ROOT)  # the benchmark's corpus path is relative to the repository
    monkeypatch.syspath_prepend(str(ROOT / "tools/retrieval-eval"))
    import measure_no_answer

    return measure_no_answer


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _present_words(words: list[str], language: str) -> list[str]:
    paths = sorted((CORPUS / language).rglob("*.md"))
    assert len(paths) == 24
    corpus = _fold("\n".join(path.read_text(encoding="utf-8") for path in paths))
    return [word for word in words if _fold(word) in corpus]


def test_far_domain_subject_words_are_not_in_the_corpus(evaluation):
    queries = json.loads(evaluation.FIXTURE.read_text(encoding="utf-8"))
    assert Counter(query["language"] for query in queries) == {"en": 15, "ko": 15}
    assert len({query["id"] for query in queries}) == 30
    assert len({query["text"] for query in queries}) == 30
    for query in queries:
        assert query["absent"] and all(word.strip() for word in query["absent"])
        assert all(_fold(word) in _fold(query["text"]) for word in query["absent"])
        assert _present_words(query["absent"], query["language"]) == [], query["id"]
    # Each control is a word of a query above that only its own language's files hold.
    assert _present_words(["minutes", "교체"], "en") == ["minutes"]
    assert _present_words(["minutes", "교체"], "ko") == ["교체"]


class _Stub:
    """A runtime whose stores index nothing and score a query from its text and files."""

    def __init__(self):
        self.stores = []
        self.events = []
        self.fail = None
        self.storage_closed = True
        self.stats = {}
        # (top_k, identity, scores); a score of None stands for the store's own.
        self.calls = [(50, "e5", [None, 0.0])]

    @staticmethod
    def score(language: str, text: str, topics) -> float:
        missing = [index for index, topic in enumerate(TOPICS, 1) if topic not in topics]
        return zlib.crc32(f"{language} {text}".encode()) - sum(missing) / 100_000

    async def create_components(self, config, **kwargs):
        store = SimpleNamespace(config=config, kwargs=kwargs, texts=[], files=[])
        stub = self
        self.stores.append(store)

        class Storage:
            fts_tokenizer_effective = config.search.tokenizer

            async def dense_search(self, embedding, *, top_k, probe_identity, scores):
                return [SimpleNamespace(score=score) for score in scores]

        class IndexEngine:
            async def index_path(self, root, recursive):
                store.root = root
                store.files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*.md"))
                store.same_text = all(
                    (root / name).read_bytes() == (CORPUS / name).read_bytes()
                    for name in store.files
                )
                n = len(store.files)
                return SimpleNamespace(
                    total_files=n,
                    total_chunks=n * 4,
                    indexed_chunks=n * 4,
                    blocked_files=0,
                    errors=["unreadable"] if stub.fail == "index" else [],
                )

        class Pipeline:
            async def search(self, text, **kwargs):
                if stub.fail == "search":
                    raise ValueError("search failed")
                store.texts.append(text)
                store.search_kwargs = kwargs
                language = store.files[0].split("/")[0]
                own = stub.score(language, text, {name.split("/")[1] for name in store.files})
                for top_k, identity, scores in stub.calls:
                    await components.storage.dense_search(
                        [0.0],
                        top_k=top_k,
                        probe_identity=identity,
                        scores=[own if score is None else score for score in scores],
                    )
                fused = [SimpleNamespace(score=0.03)]
                stats = {"dense_candidates": 2, "score_scale": "rrf"} | stub.stats
                return fused, RetrievalStats(**stats)

        components = SimpleNamespace(
            storage=Storage(), index_engine=IndexEngine(), search_pipeline=Pipeline()
        )
        return components

    async def close_components(self, components):
        self.events.append(("closed", self.stores[-1].root.is_dir()))
        return SimpleNamespace(storage_closed=self.storage_closed)


@pytest.fixture
def stub(evaluation, monkeypatch):
    stub = _Stub()
    monkeypatch.setattr(evaluation.runtime, "create_components", stub.create_components)
    monkeypatch.setattr(evaluation.runtime, "close_components", stub.close_components)
    return stub


def _measure_one(evaluation, topic=None):
    search = evaluation.Search("answerable", "q", "stale cache entries", 1.0)
    return asyncio.run(
        evaluation.measure_store(evaluation._load_benchmark(), "en", topic, [search])
    )


def test_every_query_is_measured_on_its_own_stores(evaluation, stub):
    rows = asyncio.run(evaluation.measure())

    benchmark = evaluation._load_benchmark()
    holdout = [
        query
        for query in benchmark._load_sibling("query_holdout_v2").QUERIES
        if query.type in ("direct", "paraphrase", "underspecified")
    ]
    far_domain = json.loads(evaluation.FIXTURE.read_text(encoding="utf-8"))
    expected = []
    for language in ("en", "ko"):
        nothing_left = {f"v2-{name}-{language}" for name in NOTHING_LEFT[language].split()}
        mine = [query for query in holdout if query.lang == language]
        assert len(mine) == 30
        for query in mine:
            topic = query.targets[0].split("/")[0]
            left = 0.0 if query.query_id in nothing_left else 0.5
            full = stub.score(language, query.text, TOPICS)
            reduced = stub.score(language, query.text, set(TOPICS) - {topic})
            assert reduced < full
            expected += [
                evaluation.Row(language, "answerable", query.query_id, None, 1.0, full),
                evaluation.Row(language, "topic_removed", query.query_id, topic, left, reduced),
            ]
        expected += [
            evaluation.Row(
                language, "far_domain", q["id"], None, None, stub.score(language, q["text"], TOPICS)
            )
            for q in far_domain
            if q["language"] == language
        ]
    assert len(rows) == 150
    assert set(rows) == set(expected)

    assert len(stub.stores) == 14
    assert Counter(len(store.files) for store in stub.stores) == {24: 2, 20: 12}
    for store in stub.stores:
        assert len({name.split("/")[0] for name in store.files}) == 1
        assert store.same_text


def test_the_search_and_its_config_are_the_reported_stack(evaluation, stub):
    _measure_one(evaluation)
    store = stub.stores[0]
    assert store.search_kwargs == {"top_k": 5, "rrf_weights": [1.0, 1.0], "record": False}
    assert store.kwargs == {"load_ambient_config": False, "entity_backfill": False}
    config = store.config
    assert (config.embedding.provider, config.embedding.model, config.embedding.dimension) == (
        "onnx",
        "intfloat/multilingual-e5-small",
        384,
    )
    search = config.search
    assert (search.tokenizer, search.rrf_k) == ("unicode61", 60)
    assert (search.bm25_candidates, search.dense_candidates) == (50, 50)
    assert (search.enable_bm25, search.enable_dense) == (True, True)
    assert not config.rerank.enabled
    assert not config.query_expansion.enabled


def test_a_model_without_the_e5_profile_is_refused(evaluation, stub, monkeypatch):
    monkeypatch.setattr(evaluation, "E5_MODEL", "BAAI/bge-small-en-v1.5")
    with pytest.raises(RuntimeError, match="does not run with the E5 profile"):
        _measure_one(evaluation)
    assert stub.stores == []


LEG = (50, "e5", [0.7, 0.6])
HEADING_PROBE = (3, "e5", [0.9])


@pytest.mark.parametrize("calls", [[LEG], [HEADING_PROBE, LEG], [LEG, HEADING_PROBE]])
def test_the_score_is_read_from_the_dense_leg(evaluation, stub, calls):
    stub.calls = calls
    assert [row.dense_top for row in _measure_one(evaluation)] == [0.7]


@pytest.mark.parametrize(
    ("calls", "candidates", "message"),
    [
        ([], 2, "saw 0"),
        ([HEADING_PROBE], 1, "saw 0"),
        ([(50, None, [0.7, 0.6])], 2, "saw 0"),
        ([LEG, LEG], 2, "saw 2"),
        ([LEG], 3, "the pipeline counted 3"),
        ([(50, "e5", [])], 0, "returned 0 rows"),
    ],
)
def test_an_ambiguous_dense_read_is_refused(evaluation, stub, calls, candidates, message):
    stub.calls = calls
    stub.stats = {"dense_candidates": candidates}
    with pytest.raises(RuntimeError, match=message):
        _measure_one(evaluation)


@pytest.mark.parametrize(
    ("stats", "message"),
    [
        ({"bm25_error": "locked"}, "lost a leg: locked"),
        ({"dense_error": "no model"}, "lost a leg: no model"),
        ({"cache_hit": True}, "not a fresh hybrid search"),
        ({"rerank_applied": True}, "not a fresh hybrid search"),
        ({"score_scale": "dense"}, "not a fresh hybrid search"),
    ],
)
def test_a_search_off_the_reported_stack_is_refused(evaluation, stub, stats, message):
    stub.stats = stats
    with pytest.raises(RuntimeError, match=message):
        _measure_one(evaluation)


@pytest.mark.parametrize(
    ("fail", "error", "message"),
    [
        (None, None, None),
        ("index", RuntimeError, "incomplete en index"),
        ("search", ValueError, "search failed"),
    ],
)
def test_the_store_is_closed_and_then_removed(evaluation, stub, fail, error, message):
    stub.fail = fail
    if error is None:
        _measure_one(evaluation, "caching")
    else:
        with pytest.raises(error, match=message):
            _measure_one(evaluation, "caching")
    assert stub.events == [("closed", True)]
    assert not stub.stores[0].root.exists()


def test_a_store_that_did_not_close_is_an_error(evaluation, stub):
    stub.storage_closed = False
    with pytest.raises(RuntimeError, match="did not close"):
        _measure_one(evaluation)
    assert not stub.stores[0].root.exists()


def test_pair_order_share_counts_a_tie_as_half(evaluation):
    assert evaluation.pair_order_share([2.0, 3.0], [1.0]) == 1.0
    assert evaluation.pair_order_share([1.0], [2.0, 3.0]) == 0.0
    assert evaluation.pair_order_share([1.0, 2.0], [1.0]) == 0.75


def test_summary_and_json_hold_the_measured_rows(evaluation, capsys, tmp_path):
    def rows(language, answerable, far, removed):
        return [
            *(evaluation.Row(language, "answerable", q, None, 1.0, s) for q, s in answerable),
            *(evaluation.Row(language, "far_domain", q, None, None, s) for q, s in far),
            *(evaluation.Row(language, "topic_removed", q, "k8s", g, s) for q, g, s in removed),
        ]

    # 0.60004 and 0.60001 both print as 0.600, on either side of a comparison.
    measured = rows(
        "en",
        [("a", 0.60004), ("b", 0.7), ("c", 0.8)],
        [("f1", 0.60001), ("f2", 0.60004), ("f3", 0.65), ("f4", 0.7)],
        [("c", 0.0, 0.7), ("a", 0.0, 0.60001), ("b", 0.0, 0.7), ("c", 0.5, 0.9)],
    ) + rows(
        "ko",
        [("a", 0.3), ("b", 0.4)],
        [("f1", 0.1), ("f2", 0.2)],
        [("b", 0.0, 0.2), ("a", 0.5, 0.3), ("b", 0.5, 0.35)],
    )
    evaluation.print_summary(measured[::-1])
    printed = [line for line in capsys.readouterr().out.splitlines() if line.startswith("| ")]
    assert [line for line in printed if line[2:4] in ("EN", "KO")] == [
        "| EN | 3 | 4 | 2 | 3 | 0.750 |",
        "| KO | 2 | 2 | 0 | 0 | 1.000 |",
        "| EN | none | 3 | 2 | 1 | 0 | 2 | 0.667 |",
        "| EN | grade 0.5 | 1 | 0 | 0 | 1 | 1 | 0.000 |",
        "| KO | none | 1 | 1 | 0 | 0 | 0 | 1.000 |",
        "| KO | grade 0.5 | 2 | 1 | 1 | 0 | 2 | 0.625 |",
    ]

    evaluation.write_rows(measured, tmp_path / "rows.json")
    saved = json.loads((tmp_path / "rows.json").read_text(encoding="utf-8"))
    assert [evaluation.Row(**row) for row in saved] == measured
