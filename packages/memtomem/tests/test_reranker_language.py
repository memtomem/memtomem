"""An English-only reranker is not given queries in another script."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from memtomem.config import Mem2MemConfig, RerankConfig
from memtomem.runtime import close_components, create_components
from memtomem.search.reranker.language import reranker_reads_query

ENGLISH = "Xenova/ms-marco-MiniLM-L-6-v2"
MULTILINGUAL = "onnx-community/gte-multilingual-reranker-base"


def _config(model: str = ENGLISH, provider: str = "fastembed") -> RerankConfig:
    return RerankConfig(enabled=True, provider=provider, model=model)


@pytest.mark.parametrize(
    "query",
    [
        "백업 정책",
        "HPA 설정",
        "k8s 팟",
        unicodedata.normalize("NFD", "백업"),
        "备份",
        "バックアップ",
        "резервное копирование",
        "النسخ الاحتياطي",
        "ο λόγος",
    ],
)
def test_english_model_does_not_read_other_scripts(query):
    assert reranker_reads_query(_config(), query) is False


@pytest.mark.parametrize(
    "query",
    [
        "nightly backup policy",
        "café déjà vu",
        unicodedata.normalize("NFD", "café déjà vu"),
        "Python λ function",
        "latency 50 µs",
        "ＡＰＩ timeout",
        "donʼt retry",
        "Hawaiʻi backup",
        "click ˇ to expand",
        "404 -> 502?",
        "ship it 🚀",
        "2026-12-23",
        "",
    ],
)
def test_english_model_reads_latin_text_and_notation(query):
    assert reranker_reads_query(_config(), query) is True


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("fastembed", ENGLISH),
        ("FastEmbed", ENGLISH.lower()),
        ("fastembed", "Xenova/ms-marco-MiniLM-L-12-v2"),
        ("fastembed", "jinaai/jina-reranker-v1-tiny-en"),
        ("fastembed", "jinaai/jina-reranker-v1-turbo-en"),
        ("local", "cross-encoder/ms-marco-MiniLM-L-6-v2"),
        ("local", "cross-encoder/ms-marco-MiniLM-L-12-v2"),
        ("Cohere", "rerank-english-v3.0"),
    ],
)
def test_every_listed_model_skips_korean(provider, model):
    assert reranker_reads_query(_config(model, provider), "백업 정책") is False
    assert reranker_reads_query(_config(model, provider), "backup policy") is True


@pytest.mark.parametrize(
    ("provider", "model"),
    [
        ("fastembed", MULTILINGUAL),
        ("fastembed", "jinaai/jina-reranker-v2-base-multilingual"),
        ("fastembed", "someone/custom-reranker"),
        ("cohere", "rerank-multilingual-v3.0"),
        ("local", ENGLISH),
        ("local", "/models/ms-marco-MiniLM-L-6-v2"),
    ],
)
def test_other_models_read_every_query(provider, model):
    assert reranker_reads_query(_config(model, provider), "백업 정책") is True


class _RecordingReranker:
    """Reverses the candidates, so a reranked list differs from the fused one."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def rerank(self, query, results, top_k):
        self.queries.append(query)
        return [
            replace(r, rank=i + 1, source="reranked")
            for i, r in enumerate(list(reversed(results))[:top_k])
        ]

    async def close(self) -> None:
        pass


@pytest.fixture
async def comp(tmp_path):
    memories = tmp_path / "memories"
    memories.mkdir()
    for i in range(6):
        body = "nightly backup policy " * (i + 1) + "백업 정책 " * (i + 1)
        (memories / f"note{i}.md").write_text(f"# Note {i}\n\n{body}\n", encoding="utf-8")
    config = Mem2MemConfig(
        storage={"sqlite_path": tmp_path / "gate.db"},
        indexing={"memory_dirs": [memories]},
        embedding={"provider": "none", "model": "", "dimension": 0},
    )
    components = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        await components.index_engine.index_path(memories, recursive=True)
        yield components
    finally:
        await close_components(components)


async def _search(comp, query, **kwargs):
    results, stats = await comp.search_pipeline.search(query, top_k=3, **kwargs)
    assert len(results) == 3
    return [r.chunk.id for r in results], stats


async def test_skipped_query_is_the_same_search_as_rerank_false(comp):
    fake = _RecordingReranker()
    await comp.search_pipeline.swap_reranker(fake, _config())

    fused, off = await _search(comp, "백업 정책", rerank=False, record=False)
    ids, stats = await _search(comp, "백업 정책", rerank=True, record=False)
    assert fake.queries == []
    assert ids == fused
    # The pool is not widened either: six notes match, three are asked for.
    assert stats.fused_total == off.fused_total == 3
    assert stats.score_scale == off.score_scale
    assert (stats.rerank_applied, stats.reranker_model) == (False, None)

    fused, _ = await _search(comp, "backup policy", rerank=False, record=False)
    ids, stats = await _search(comp, "backup policy", record=False)
    assert fake.queries == ["backup policy"]
    assert ids != fused
    assert (stats.rerank_applied, stats.score_scale) == (True, "rerank")


async def test_swapping_in_a_multilingual_model_is_not_answered_from_the_cache(comp):
    await comp.search_pipeline.swap_reranker(_RecordingReranker(), _config())
    skipped, stats = await _search(comp, "백업 정책")
    assert stats.rerank_applied is False
    _, stats = await _search(comp, "백업 정책")
    assert stats.cache_hit is True

    multilingual = _RecordingReranker()
    await comp.search_pipeline.swap_reranker(multilingual, _config(MULTILINGUAL))
    ids, stats = await _search(comp, "백업 정책")
    assert multilingual.queries == ["백업 정책"]
    assert (stats.cache_hit, stats.rerank_applied) == (False, True)
    assert ids != skipped


async def test_tags_added_by_expansion_do_not_decide(comp, monkeypatch):
    fake = _RecordingReranker()
    await comp.search_pipeline.swap_reranker(fake, _config())
    pipeline = comp.search_pipeline
    monkeypatch.setattr(
        pipeline, "_expansion_config", SimpleNamespace(enabled=True, strategy="tags", max_terms=3)
    )
    monkeypatch.setattr(
        "memtomem.search.expansion.expand_query_tags",
        AsyncMock(return_value="backup policy 백업"),
    )
    _, stats = await _search(comp, "backup policy", record=False)
    assert fake.queries == ["backup policy 백업"]
    assert stats.rerank_applied is True


async def test_hint_explains_a_skip_on_a_miss_and_on_a_cache_hit(comp, monkeypatch):
    from memtomem.server.tools import search as tool

    app = SimpleNamespace(
        search_pipeline=comp.search_pipeline,
        config=comp.config,
        current_namespace=None,
        project_root=None,
        webhook_manager=None,
    )
    monkeypatch.setattr(tool, "_get_app_initialized", AsyncMock(return_value=app))
    monkeypatch.setattr(tool, "_announce_dim_mismatch_once", AsyncMock(return_value=None))
    await comp.search_pipeline.swap_reranker(_RecordingReranker(), _config())

    async def ask(output_format):
        return await tool.mem_search(
            query="백업 정책",
            top_k=3,
            rerank=True,
            output_format=output_format,
            ctx=SimpleNamespace(),
        )

    for _ in range(2):  # a miss, then a cache hit
        assert "reads English only" in await ask("compact")
        hints = json.loads(await ask("structured"))["hints"]
        assert len([h for h in hints if "reads English only" in h]) == 1
