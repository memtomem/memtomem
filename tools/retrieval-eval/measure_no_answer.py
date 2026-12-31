"""Measure the dense leg's rank-1 score on queries the store can and cannot answer."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import memtomem.runtime as runtime
from memtomem.embedding.profiles import E5_MODEL

FIXTURE = Path(__file__).with_name("no_answer_queries.json")
LANGUAGES = ("en", "ko")
QUERY_TYPES = frozenset({"direct", "paraphrase", "underspecified"})
TOP_K = 5
RRF_K = 60
CANDIDATE_K = 50


@dataclass(frozen=True)
class Search:
    group: str
    query_id: str
    text: str
    # Highest benchmark grade among the chunks the store holds for the query;
    # None for a far-domain query, which the benchmark does not tag.
    tagged_grade_left: float | None


@dataclass(frozen=True)
class Row:
    language: str
    group: str
    query_id: str
    removed_topic: str | None
    tagged_grade_left: float | None
    dense_top: float


def _load_benchmark() -> Any:
    path = Path(__file__).with_name("benchmark_v2.py")
    spec = importlib.util.spec_from_file_location("no_answer_benchmark_v2", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _build_config(benchmark: Any, tmp: Path, memory_root: Path) -> Any:
    config = benchmark._build_config(
        tmp=tmp,
        memory_root=memory_root,
        embedding_model=E5_MODEL,
        embedding_dimension=384,
        tokenizer="unicode61",
        reranker_model=None,
        reranker_pool=20,
        rrf_k=RRF_K,
        candidate_k=CANDIDATE_K,
    )
    resolved = benchmark._resolved_settings(config)
    if resolved["max_sequence_tokens"] != 512 or resolved["chunk_input_prefix"] != "passage: ":
        raise RuntimeError(f"{config.embedding.model} does not run with the E5 profile: {resolved}")
    if config.query_expansion.enabled:
        raise RuntimeError("query expansion would change the embedded query")
    return config


async def _dense_top(components: Any, calls: list[tuple[Any, Any, list[Any]]], text: str) -> float:
    """Search once and return the first score of the pipeline's own dense call."""
    calls.clear()
    _, stats = await components.search_pipeline.search(
        text, top_k=TOP_K, rrf_weights=[1.0, 1.0], record=False
    )
    if stats.bm25_error or stats.dense_error:
        raise RuntimeError(f"{text!r} lost a leg: {stats.bm25_error or stats.dense_error}")
    if stats.cache_hit or stats.rerank_applied or stats.score_scale != "rrf":
        raise RuntimeError(f"{text!r} was not a fresh hybrid search: {stats}")
    # The session-summary rescue asks for as many rows, also with an identity.
    # It needs summaries, which these stores lack; with two such calls the
    # dense leg could not be told apart, so that is refused as well.
    legs = [rows for top_k, identity, rows in calls if top_k == CANDIDATE_K and identity]
    if len(legs) != 1:
        raise RuntimeError(f"{text!r}: expected one dense-leg call, saw {len(legs)}")
    if not legs[0] or len(legs[0]) != stats.dense_candidates:
        raise RuntimeError(
            f"{text!r}: the dense call returned {len(legs[0])} rows, "
            f"the pipeline counted {stats.dense_candidates}"
        )
    return legs[0][0].score


async def measure_store(
    benchmark: Any, language: str, removed_topic: str | None, searches: list[Search]
) -> list[Row]:
    """Index one language, without one topic's files if named, and search it."""
    with TemporaryDirectory(prefix="no_answer_") as name:
        tmp = Path(name)
        memory_root = tmp / "memories"
        shutil.copytree(benchmark.FIXTURE_ROOT / language, memory_root / language)
        if removed_topic is not None:
            shutil.rmtree(memory_root / language / removed_topic)
        kept = [
            chunk
            for chunk in benchmark.collect_tagged_chunks()
            if chunk.lang == language and chunk.topic != removed_topic
        ]
        files = len({chunk.key.split("|", 1)[0] for chunk in kept})
        config = _build_config(benchmark, tmp, memory_root)
        components = await runtime.create_components(
            config, load_ambient_config=False, entity_backfill=False
        )
        try:
            stats = await components.index_engine.index_path(memory_root, recursive=True)
            observed = (
                stats.total_files,
                stats.total_chunks,
                stats.indexed_chunks,
                stats.blocked_files,
                len(stats.errors),
            )
            if observed != (files, len(kept), len(kept), 0, 0):
                raise RuntimeError(
                    f"incomplete {language} index without {removed_topic}: {observed}"
                )
            if components.storage.fts_tokenizer_effective != "unicode61":
                raise RuntimeError(f"indexed with {components.storage.fts_tokenizer_effective}")

            calls: list[tuple[Any, Any, list[Any]]] = []
            dense_search = components.storage.dense_search

            async def recording(embedding: list[float], **kwargs: Any) -> list[Any]:
                rows = await dense_search(embedding, **kwargs)
                calls.append((kwargs.get("top_k"), kwargs.get("probe_identity"), rows))
                return rows

            components.storage.dense_search = recording
            return [
                Row(
                    language,
                    search.group,
                    search.query_id,
                    removed_topic,
                    search.tagged_grade_left,
                    await _dense_top(components, calls, search.text),
                )
                for search in searches
            ]
        finally:
            closed = await runtime.close_components(components)
            if not closed.storage_closed:
                raise RuntimeError(f"the {language} store without {removed_topic} did not close")


async def measure() -> list[Row]:
    benchmark = _load_benchmark()
    chunks = benchmark.collect_tagged_chunks()
    holdout = [
        query
        for query in benchmark._load_sibling("query_holdout_v2").QUERIES
        if query.type in QUERY_TYPES
    ]
    far_domain = json.loads(FIXTURE.read_text(encoding="utf-8"))

    def tagged_grade_left(query: Any, removed_topic: str | None) -> float:
        held = [c for c in chunks if c.lang == query.lang and c.topic != removed_topic]
        return max(benchmark.build_qrels(query, held)["relevant"].values(), default=0.0)

    rows: list[Row] = []
    for language in LANGUAGES:
        queries = [query for query in holdout if query.lang == language]
        full = [
            Search("answerable", q.query_id, q.text, tagged_grade_left(q, None)) for q in queries
        ]
        full += [
            Search("far_domain", q["id"], q["text"], None)
            for q in far_domain
            if q["language"] == language
        ]
        rows += await measure_store(benchmark, language, None, full)
        for topic in sorted({chunk.topic for chunk in chunks if chunk.lang == language}):
            removed = [
                Search("topic_removed", q.query_id, q.text, tagged_grade_left(q, topic))
                for q in queries
                if benchmark._target_topics(q) == {topic}
            ]
            rows += await measure_store(benchmark, language, topic, removed)
    return rows


def pair_order_share(answerable: list[float], other: list[float]) -> float:
    """Share of pairs in which the answerable score is higher; a tie counts half."""
    points = sum((a > o) + 0.5 * (a == o) for a in answerable for o in other)
    return points / (len(answerable) * len(other))


def print_summary(rows: list[Row]) -> None:
    def select(language: str, group: str) -> list[Row]:
        return [row for row in rows if row.language == language and row.group == group]

    print(f"Model: {E5_MODEL}\n")
    print(
        "| Language | Answerable | Far-domain | Answerable ≤ far-domain max "
        "| Far-domain ≥ answerable min | Pair order share |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for language in LANGUAGES:
        answerable = [row.dense_top for row in select(language, "answerable")]
        far = [row.dense_top for row in select(language, "far_domain")]
        print(
            f"| {language.upper()} | {len(answerable)} | {len(far)} "
            f"| {sum(score <= max(far) for score in answerable)} "
            f"| {sum(score >= min(answerable) for score in far)} "
            f"| {pair_order_share(answerable, far):.3f} |"
        )
    print(
        "\n| Language | Tagged chunks left | Queries | Lower | Equal | Higher "
        "| ≥ answerable min | Pair order share |"
    )
    print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for language in LANGUAGES:
        full = {row.query_id: row.dense_top for row in select(language, "answerable")}
        for grade, label in ((0.0, "none"), (0.5, "grade 0.5")):
            left = [
                row for row in select(language, "topic_removed") if row.tagged_grade_left == grade
            ]
            scores = [row.dense_top for row in left]
            print(
                f"| {language.upper()} | {label} | {len(left)} "
                f"| {sum(row.dense_top < full[row.query_id] for row in left)} "
                f"| {sum(row.dense_top == full[row.query_id] for row in left)} "
                f"| {sum(row.dense_top > full[row.query_id] for row in left)} "
                f"| {sum(score >= min(full.values()) for score in scores)} "
                f"| {pair_order_share(list(full.values()), scores):.3f} |"
            )


def write_rows(rows: list[Row], path: Path) -> None:
    lines = ",\n".join(json.dumps(asdict(row)) for row in rows)
    path.write_text(f"[\n{lines}\n]\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, help="also write every row, unrounded, to this file")
    args = parser.parse_args()
    rows = asyncio.run(measure())
    print_summary(rows)
    if args.json:
        write_rows(rows, args.json)


if __name__ == "__main__":
    main()
