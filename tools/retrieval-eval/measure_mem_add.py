"""Measure mem_add warnings on untagged, single-entry files in both ONNX profiles."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from measure_similarity_pairs import FIXTURE, score_range

from memtomem.config import Mem2MemConfig
from memtomem.embedding.profiles import BGE_M3_MODEL, E5_MODEL
from memtomem.runtime.components import Components, close_components, create_components
from memtomem.search.dedup import nearest_stored_neighbours
from memtomem.server.tools.memory_crud import _DUPLICATE_DENSE_MIN, _is_repost
from memtomem.tools.memory_writer import _render_entry_block

# Alternate heading and a meaning-preserving word substitution in the original.
EDITS = {
    "en-returns": ("Lamp refunds", "thirty", "30"),
    "en-night-bus": ("Market Square stop", "skips", "bypasses"),
    "en-lending": ("Projector loans", "staff", "employees"),
    "en-water": ("West bed schedule", "watered", "irrigated"),
    "ko-hall": ("취소 시 환불", "사흘", "3일"),
    "ko-ferry": ("자전거 운송", "접이식", "폴딩"),
    "ko-museum": ("사진 촬영", "사진을", "사진들을"),
    "ko-bakery": ("식빵 찾는 시간", "수령할", "찾아갈"),
    "en-rehearsal": ("Final movement", "decides", "determines"),
    "ko-reading": ("마지막 작품", "결정합니다.", "정합니다."),
}
START = "2026-01-01T09:00:00+00:00"
LATER = "2026-01-02T14:30:00+00:00"


def entry(title: str, body: str, created: str = LATER) -> str:
    return _render_entry_block(body, title, None, created=created, untitled_heading=str)


def entries(group: dict) -> dict[str, str]:
    title, body = group["heading"], group["stored"]
    alternate, old, new = EDITS[group["id"]]
    return {
        "identical": entry(title, body, START),
        "later": entry(title, body),
        "retitled": entry(alternate, body),
        "one_word": entry(title, body.replace(old, new, 1)),
        **{
            label: entry(title, text)
            for label, text in group["variants"].items()
            if label != "restatement"
        },
    }


async def index(comp: Components, path: Path, block: str):
    path.write_text(block, encoding="utf-8")
    stats = await comp.index_engine.index_file(path, force=True)
    if stats.errors or stats.indexed_chunks != 1:
        raise ValueError(f"Expected one chunk in {path}: {stats}")
    return stats.new_chunk_ids


async def measure(root: Path, model: str, dimension: int) -> None:
    config = Mem2MemConfig.without_environment(
        storage={"sqlite_path": root / "pairs.db"},
        indexing={"memory_dirs": [root]},
        embedding={"provider": "onnx", "model": model, "dimension": dimension, "threads": 2},
    )
    comp = await create_components(config, load_ambient_config=False, entity_backfill=False)
    scores = defaultdict(list)
    warnings = defaultdict(int)
    try:
        for group in json.loads(FIXTURE.read_text(encoding="utf-8")):
            cases = entries(group)
            await index(comp, root / "archive.md", cases["identical"])
            for label, block in cases.items():
                ids = await index(comp, root / "inbox.md", block)
                (match,) = await nearest_stored_neighbours(
                    comp.storage,
                    ids,
                    exclude_ids=ids,
                    per_probe_k=3,
                    namespace_filter=None,
                    project_context_root=None,
                    as_of_unix=int(datetime.fromisoformat(LATER).timestamp()),
                )
                key = group["language"], label
                scores[key].append(match.score)
                body = block.split("\n\n", 2)[2].strip()
                if match.score >= _DUPLICATE_DENSE_MIN or await _is_repost(
                    comp.storage, match.chunk, body
                ):
                    warnings[key] += 1
    finally:
        await close_components(comp)
    thresholds = (0.75, 0.80, _DUPLICATE_DENSE_MIN, 0.90)
    print(model, "language relation min / median / max", *thresholds, "with_repost", "pairs")
    for key, values in scores.items():
        hits = [sum(s >= cutoff for s in values) for cutoff in thresholds]
        print(*key, score_range(values), *hits, warnings[key], len(values))


if __name__ == "__main__":
    logging.disable(logging.INFO)
    for model, dimension in [(E5_MODEL, 384), (BGE_M3_MODEL, 1024)]:
        with TemporaryDirectory() as tmp:
            asyncio.run(measure(Path(tmp).resolve(), model, dimension))
