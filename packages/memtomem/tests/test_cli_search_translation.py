"""Opt-in English query translation through the public CLI."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from memtomem.cli import cli
from memtomem.models import SearchResult
from memtomem.search.pipeline import RetrievalStats

from helpers import make_chunk

QUERY = "캐시 무효화"
ENGLISH = "cache invalidation"


def setup_search(monkeypatch, provider):
    original = make_chunk("Original match", source="original.md")
    shared = make_chunk("Shared match", source="shared.md")
    translated = make_chunk("Translated match", source="translated.md")

    def results(chunks):
        return [
            SearchResult(chunk=chunk, score=2 / rank, rank=rank, source="reranked")
            for rank, chunk in enumerate(chunks, 1)
        ]

    stats = RetrievalStats(score_scale="rerank", reranker_model="example-model", final_total=2)
    search = AsyncMock(
        side_effect=[
            (results([original, shared]), stats),
            (results([shared, translated]), stats),
        ]
    )

    @asynccontextmanager
    async def fake_components():
        yield SimpleNamespace(
            llm=provider,
            search_pipeline=SimpleNamespace(search=search),
            config=SimpleNamespace(indexing=SimpleNamespace(project_memory_dirs=[])),
        )

    monkeypatch.setattr("memtomem.cli._bootstrap.cli_components", fake_components)
    return search


def test_translate_fuses_and_preserves_filters(monkeypatch):
    provider = SimpleNamespace(generate=AsyncMock(return_value=f"```text\n{ENGLISH}\n```"))
    search = setup_search(monkeypatch, provider)
    result = CliRunner().invoke(
        cli,
        [
            "search",
            QUERY,
            "--translate",
            "en",
            "--json",
            "--top-k",
            "3",
            "--source-filter",
            ".md",
            "--tag-filter",
            "cache",
            "--namespace",
            "work",
            "--scope",
            "user",
            "--as-of",
            "2026-Q1",
            "--no-rerank",
        ],
    )
    assert result.exit_code == 0, result.output
    assert provider.generate.await_args.args == (QUERY,)
    raw, english = [call.kwargs for call in search.await_args_list]
    assert raw.pop("query") == QUERY
    assert english.pop("query") == ENGLISH
    assert raw.pop("record") is True
    assert english.pop("record") is False
    assert raw == english
    assert raw["top_k"] == 3
    assert raw["namespace"] == "work"
    assert raw["scope"] == "user"
    assert raw["as_of_unix"] is not None
    assert raw["source_filter"] == ".md"
    assert raw["tag_filter"] == "cache"
    assert raw["rerank"] is False
    rows = json.loads(result.stdout)
    assert [row["content"] for row in rows] == [
        "Shared match",
        "Original match",
        "Translated match",
    ]
    assert [row["rank"] for row in rows] == [1, 2, 3]
    assert all(row["score_scale"] == "rrf" and "reranker" not in row for row in rows)


@pytest.mark.parametrize(
    ("outcome", "warning"),
    [
        (None, "requires a configured LLM"),
        (" ", "translation was empty"),
        (TimeoutError("private endpoint example"), "translation failed"),
        (QUERY, ""),
    ],
)
def test_translate_falls_back_to_original(monkeypatch, outcome, warning):
    provider = None
    if outcome is not None:
        generate = (
            AsyncMock(side_effect=outcome)
            if isinstance(outcome, Exception)
            else AsyncMock(return_value=outcome)
        )
        provider = SimpleNamespace(generate=generate)
    search = setup_search(monkeypatch, provider)
    result = CliRunner().invoke(cli, ["search", QUERY, "--translate", "en", "--json"])
    assert result.exit_code == 0, result.output
    assert search.await_count == 1
    if warning:
        assert warning in result.stderr
    else:
        assert result.stderr == ""
    assert "private endpoint example" not in result.output
    rows = json.loads(result.stdout)
    assert rows[0]["content"] == "Original match"
    assert rows[0]["score_scale"] == "rerank"


def test_search_without_translate_never_calls_provider(monkeypatch):
    provider = SimpleNamespace(generate=AsyncMock())
    search = setup_search(monkeypatch, provider)
    result = CliRunner().invoke(cli, ["search", QUERY, "--json"])
    assert result.exit_code == 0, result.output
    provider.generate.assert_not_awaited()
    assert search.await_count == 1
