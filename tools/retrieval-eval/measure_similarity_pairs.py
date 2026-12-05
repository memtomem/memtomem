"""Measure the E5 conflict and near-duplicate scores on labelled EN/KO pairs."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from memtomem.config import Mem2MemConfig
from memtomem.embedding.profiles import E5_MODEL
from memtomem.runtime.components import Components, close_components, create_components
from memtomem.search.conflict import DENSE_SCORE_THRESHOLD, find_neighbours
from memtomem.search.dedup import DEFAULT_NEAR_THRESHOLD as DEDUP_CUTOFF
from memtomem.search.dedup import DedupScanner

FIXTURE = Path(__file__).with_name("similarity_pairs.json")
# The near-duplicate cutoff evaluated in #2468.


@dataclass(frozen=True)
class Measurement:
    group: str
    language: str
    length: str
    relation: str
    conflict_dense: float
    jaccard: float
    neighbour_label: str
    dedup_dense: float


async def index_note(comp: Components, path: Path, heading: str, body: str) -> None:
    path.write_text(f"## {heading}\n\n{body}\n", encoding="utf-8")
    stats = await comp.index_engine.index_file(path, force=True)
    if stats.errors or stats.indexed_chunks != 1:
        raise ValueError(f"Expected one indexed chunk for {heading!r} in {path}: {stats}")


async def measure(root: Path) -> list[Measurement]:
    stored, incoming = root / "archive" / "notes.md", root / "inbox" / "notes.md"
    stored.parent.mkdir()
    incoming.parent.mkdir()
    config = Mem2MemConfig.without_environment(
        storage={"sqlite_path": root / "pairs.db"},
        indexing={"memory_dirs": [root]},
        embedding={"provider": "onnx", "model": E5_MODEL, "threads": 2},
    )
    comp = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        scanner = DedupScanner(comp.storage)
        rows = []
        for group in json.loads(FIXTURE.read_text(encoding="utf-8")):
            await index_note(comp, stored, group["heading"], group["stored"])
            for relation, body in group["variants"].items():
                await index_note(comp, incoming, group["heading"], body)
                neighbours = await find_neighbours(body, comp.storage, comp.embedder, top_k=2)
                (reference,) = [n for n in neighbours if n.chunk.metadata.source_file == stored]
                # The store holds only this pair. Open the filter to observe both
                # sides of 0.92, using the near scanner's actual stored vectors.
                (pair,) = await scanner.scan(threshold=0.0)
                if pair.exact:
                    raise ValueError(
                        f"{group['id']}/{relation} bypassed dense search by exact hash"
                    )
                rows.append(
                    Measurement(
                        group["id"],
                        group["language"],
                        group["length"],
                        relation,
                        reference.dense_score,
                        reference.text_overlap,
                        reference.label,
                        pair.score,
                    )
                )
        return rows
    finally:
        await close_components(comp)


def score_range(values: list[float]) -> str:
    return f"{min(values):.3f} / {median(values):.3f} / {max(values):.3f}"


def print_summary(rows: list[Measurement]) -> None:
    groups = defaultdict(list)
    for row in rows:
        groups[row.language, row.relation].append(row)
    print(
        "| Language | Relation | Pairs | Conflict min / median / max | "
        f"Dense ≥ {DENSE_SCORE_THRESHOLD} | potential_conflict | "
        f"Dedup min / median / max | Dense ≥ {DEDUP_CUTOFF} |"
    )
    print("| --- | --- | ---: | --- | ---: | ---: | --- | ---: |")
    for (language, relation), group in groups.items():
        conflict = [r.conflict_dense for r in group]
        dedup = [r.dedup_dense for r in group]
        print(
            f"| {language} | {relation} | {len(group)} | {score_range(conflict)} | "
            f"{sum(s >= DENSE_SCORE_THRESHOLD for s in conflict)} | "
            f"{sum(r.neighbour_label == 'potential_conflict' for r in group)} | "
            f"{score_range(dedup)} | {sum(s >= DEDUP_CUTOFF for s in dedup)} |"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", action="store_true", help="emit the individual pairs")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        rows = asyncio.run(measure(Path(tmp).resolve()))
    if args.csv:
        writer = csv.DictWriter(sys.stdout, fieldnames=asdict(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(asdict(row) for row in rows)
    else:
        print_summary(rows)
