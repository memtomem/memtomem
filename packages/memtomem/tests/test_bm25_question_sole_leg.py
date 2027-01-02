"""A question matches any of its words when keyword search is the only leg.

With the all-words pass first, one chunk that held every word by chance was
returned alone, without the notes that each hold part of the answer.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from helpers import isolate_memtomem_env, make_chunk
from memtomem.config import (
    Mem2MemConfig,
    QueryExpansionConfig,
    SearchConfig,
    SessionSummaryConfig,
)
from memtomem.runtime import close_components, create_components
from memtomem.search.pipeline import SearchPipeline
from memtomem.storage import fts_tokenizer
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
        "WHAT PLAN",
        "",
    ],
)
def test_not_questions(query):
    assert not is_question(query)


async def _seed(storage) -> None:
    await storage.upsert_chunks([make_chunk(t, source=f"{i}.md") for i, t in enumerate(NOTES)])


def test_a_long_run_of_punctuation_takes_linear_time():
    """Stripping it with ``[^\\w]+$`` tried every start: 9,000 took 0.3 s."""
    word = "x" + "-" * 50_000 + "y"
    start = time.process_time()
    assert not is_question(f"{word} test")
    assert time.process_time() - start < 2


async def _found(storage, query, **kwargs) -> set[str]:
    return {r.chunk.content for r in await storage.bm25_search(query, top_k=10, **kwargs)}


async def test_any_word_skips_the_all_words_pass(storage):
    await _seed(storage)
    assert await _found(storage, QUESTION) == {CHANCE}
    assert await _found(storage, QUESTION, any_word=True) == set(NOTES)


@pytest.mark.parametrize(
    "query, whole, part",
    [
        ("設定方法 一覧？", "設定方法の話、一覧", "設定だけ"),
        ("数据库 备份？", "数据库的备份", "数据库迁移"),
    ],
)
async def test_a_japanese_or_chinese_question(storage, query, whole, part):
    await storage.upsert_chunks([make_chunk(whole, source="a.md"), make_chunk(part, source="b.md")])
    assert is_question(query)
    assert await _found(storage, query) == {whole}
    assert await _found(storage, query, any_word=True) == {whole, part}


async def test_a_question_that_names_a_file_the_store_does_not_hold(storage):
    """``missing.py`` reads as a cited path. With no such file it is a question like any other."""
    chance, part = "Does missing.py retry? Nobody knew.", "The retry settings live in config."
    await storage.upsert_chunks(
        [make_chunk(chance, source="a.md"), make_chunk(part, source="b.md")]
    )
    query = "Does missing.py retry?"
    assert is_question(query)
    assert await _found(storage, query) == {chance}
    assert await _found(storage, query, any_word=True) == {chance, part}


async def test_a_question_that_names_a_file_the_store_holds(storage):
    """The file's chunks are found by its path. The notes still match by any word."""
    note, code, other = "Does present.py retry? It does.", "def retry(): ...", "retry settings"
    await storage.upsert_chunks(
        [
            make_chunk(note, source="a.md"),
            make_chunk(code, source="src/present.py"),
            make_chunk(other, source="b.md"),
        ]
    )
    query = "Does present.py retry?"
    assert await _found(storage, query) == {note, code}
    assert await _found(storage, query, any_word=True) == {note, code, other}


async def test_a_question_that_is_only_a_file_name_matches_no_note_by_its_words(storage):
    """``Update plan.md?`` names a file. ``update`` in a note is not what was asked for."""
    cited, note = "milestones", "Update the changelog before the release."
    await storage.upsert_chunks(
        [make_chunk(cited, source="docs/Update plan.md"), make_chunk(note, source="b.md")]
    )
    query = "Update plan.md?"
    assert is_question(query)
    assert await _found(storage, query, any_word=True) == {cited}


async def test_a_question_does_not_match_the_words_of_the_file_name_it_cites(storage):
    """``My plan.md timeout?``: ``My`` is part of the name, ``timeout`` is what is asked."""
    cited, diary, answer = "milestones", "My personal diary", "The timeout is ten seconds."
    await storage.upsert_chunks(
        [
            make_chunk(cited, source="docs/My plan.md"),
            make_chunk(diary, source="a.md"),
            make_chunk(answer, source="b.md"),
        ]
    )
    assert await _found(storage, "My plan.md timeout?", any_word=True) == {cited, answer}


async def test_a_file_name_still_needs_every_word(storage):
    chunks = [make_chunk("unrelated", source="my-plan.md"), make_chunk("x", source="my-other.md")]
    await storage.upsert_chunks(chunks)
    assert await _found(storage, "my plan", any_word=True) == {"unrelated"}


@pytest.mark.parametrize("installed", [True, False])
async def test_a_kiwipiepy_store_keeps_the_all_words_pass(storage, monkeypatch, installed):
    if installed:
        kiwi = SimpleNamespace(
            tokenize=lambda text: [SimpleNamespace(form=form) for form in text.split()]
        )
        monkeypatch.setattr(fts_tokenizer, "_kiwi_instance", kiwi)
    monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", not installed)
    storage.set_fts_tokenizer("kiwipiepy")
    await storage.upsert_chunks(
        [make_chunk("my plan", source="a.md"), make_chunk("my dog", source="b.md")]
    )
    assert await _found(storage, "my plan", any_word=True) == {"my plan"}


@pytest.mark.parametrize(
    "config, weights, query, expected",
    [
        (SearchConfig(), None, QUESTION, None),
        (SearchConfig(enable_dense=False), None, QUESTION, True),
        (SearchConfig(), [1.0, 0.0], QUESTION, True),
        (SearchConfig(enable_dense=False), None, "nate pets", None),
    ],
    ids=["hybrid", "dense-off", "dense-weight-0", "keywords"],
)
async def test_the_pipeline_decides_for_every_bm25_call(
    storage, monkeypatch, config, weights, query, expected
):
    """The organic call, the session-summary lookup and the rescue agree."""
    await _seed(storage)
    summary = make_chunk(CHANCE, namespace="archive:session:1", source="s.md")
    target = make_chunk("unrelated", source="t.md")
    await storage.upsert_chunks([summary, target])
    await storage.add_chunk_link(
        source_id=summary.id,
        target_id=target.id,
        link_type="summarizes",
        namespace_target="default",
    )
    calls = []
    real = storage.bm25_search

    async def spy(query, **kwargs):
        calls.append(kwargs.get("any_word"))
        return await real(query, **kwargs)

    monkeypatch.setattr(storage, "bm25_search", spy)
    pipeline = SearchPipeline(
        storage=storage,
        embedder=_Embedder(),
        config=config,
        session_summary_config=SessionSummaryConfig(expansion_score_threshold=0.0),
    )
    await pipeline.search(query, top_k=10, rrf_weights=weights)

    # Without the argument, not with False: a hybrid search calls as before.
    assert calls == [expected] * 3


async def test_expansion_does_not_change_the_decision(storage, monkeypatch):
    await _seed(storage)
    calls = []

    async def spy(query, **kwargs):
        calls.append((query, kwargs.get("any_word")))
        return []

    async def expand(query, *args, **kwargs):
        return f"{query} turtle"

    monkeypatch.setattr(storage, "bm25_search", spy)
    monkeypatch.setattr("memtomem.search.expansion.expand_query_tags", expand)
    pipeline = SearchPipeline(
        storage=storage,
        embedder=_Embedder(),
        config=SearchConfig(enable_dense=False),
        expansion_config=QueryExpansionConfig(enabled=True, strategy="tags"),
    )
    await pipeline.search("설정 방법?", top_k=10)
    assert calls == [("설정 방법? turtle", True)]


async def test_a_dense_search_that_fails_keeps_the_all_words_pass(storage):
    """The limit ``docs/guides/embeddings.md`` states: no second BM25 query on this path."""
    await _seed(storage)

    class _Broken(_Embedder):
        async def embed_query(self, query: str) -> list[float]:
            raise RuntimeError("model gone")

    pipeline = SearchPipeline(storage=storage, embedder=_Broken(), config=SearchConfig())
    results, stats = await pipeline.search(QUESTION, top_k=10)
    assert stats.dense_error
    assert {r.chunk.content for r in results} == {CHANCE}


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
