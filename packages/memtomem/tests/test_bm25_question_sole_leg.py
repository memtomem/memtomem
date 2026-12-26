"""A question matches any of its words when keyword search is the only leg.

With the all-words pass first, one chunk that held every word by chance was
returned alone, without the notes that each hold part of the answer.
"""

from __future__ import annotations

import pytest

from helpers import isolate_memtomem_env, make_chunk
from memtomem.config import Mem2MemConfig, SearchConfig
from memtomem.runtime import close_components, create_components
from memtomem.search.pipeline import SearchPipeline
from memtomem.storage.fts_tokenizer import is_question

CHANCE = "What pets does Nate have? They asked, then talked about the weather."
PART_1 = "Nate adopted a turtle."
PART_2 = "Nate has two more pets now."
NOTES = (CHANCE, PART_1, PART_2)
QUESTION = "What pets does Nate have?"


class _Embedder:
    """Counts as a working embedder; the vectors carry no meaning."""

    dimension = 1024
    model_name = "stub"

    async def embed_query(self, query: str) -> list[float]:
        return [0.1] * 1024

    async def embed_texts(self, texts) -> list[list[float]]:
        return [[0.1] * 1024 for _ in texts]


@pytest.mark.parametrize(
    "query",
    [
        QUESTION,
        "how to rotate the signing key",
        "the service I set up last week",
        "Didn\u2019t we move the registry? What's next",
        "예산을 언제 결정했나?",
        "設定はどこ？",
    ],
)
def test_questions(query):
    assert is_question(query)


@pytest.mark.parametrize(
    "query",
    [
        "retry with backoff",
        "US region failover",
        "container images host",
        "예산 결정",
        'what does "exact phrase" mean?',
        "",
    ],
)
def test_not_questions(query):
    assert not is_question(query)


async def _seed(storage) -> None:
    await storage.upsert_chunks([make_chunk(t, source=f"{i}.md") for i, t in enumerate(NOTES)])


async def test_storage_skips_the_all_words_pass_only_for_a_sole_question(storage):
    await _seed(storage)

    async def found(query, **kwargs):
        return {r.chunk.content for r in await storage.bm25_search(query, top_k=10, **kwargs)}

    assert await found(QUESTION) == {CHANCE}
    assert await found(QUESTION, sole_leg=True) == set(NOTES)
    # Keywords still require every word first.
    assert await found("nate pets", sole_leg=True) == {CHANCE, PART_2}


@pytest.mark.parametrize(
    "config, weights, sole",
    [
        (SearchConfig(), None, False),
        (SearchConfig(enable_dense=False), None, True),
        (SearchConfig(), [1.0, 0.0], True),
    ],
    ids=["hybrid", "dense-off", "dense-weight-0"],
)
async def test_the_pipeline_says_when_no_dense_search_runs(
    storage, monkeypatch, config, weights, sole
):
    await _seed(storage)
    calls = []
    real = storage.bm25_search

    async def spy(query, **kwargs):
        calls.append(kwargs)
        return await real(query, **kwargs)

    monkeypatch.setattr(storage, "bm25_search", spy)
    pipeline = SearchPipeline(storage=storage, embedder=_Embedder(), config=config)
    await pipeline.search(QUESTION, top_k=10, rrf_weights=weights)

    # A hybrid search makes the call it made before, without the argument.
    assert [kwargs.get("sole_leg") for kwargs in calls] == [True if sole else None]


async def test_the_default_install_is_searched_by_keywords_alone(tmp_path, monkeypatch):
    """No embedder: ``enable_dense`` is on and the store has no vector table."""
    isolate_memtomem_env(monkeypatch)
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "store.db"
    config.indexing.memory_dirs = [tmp_path / "memories"]
    components = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        assert config.search.enable_dense and not components.storage.dense_enabled
        await components.storage.upsert_chunks(
            [make_chunk(t, source=f"{i}.md", embedding=[]) for i, t in enumerate(NOTES)]
        )
        results, _ = await components.search_pipeline.search(QUESTION, top_k=10)
        assert {r.chunk.content for r in results} == set(NOTES)
    finally:
        await close_components(components)
