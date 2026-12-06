"""Compare stored-vector and bare-body probes on a pinned corpus of published skills."""

from __future__ import annotations

import asyncio
import csv
import subprocess
import sys
from math import dist
from pathlib import Path
from tempfile import TemporaryDirectory

from memtomem.config import Mem2MemConfig
from memtomem.embedding.profiles import E5_MODEL
from memtomem.models import Chunk
from memtomem.runtime.components import Components, close_components, create_components
from memtomem.search.dedup import DedupScanner, same_source_read_only

REVISION = "ae858ebfe9bf3ca2155917039b7b32137aa1079e"
CUTOFF = 0.92


def copy_corpus(root: Path) -> list[Path]:
    repo = Path(__file__).resolve().parents[2]
    git = ["git", "-C", str(repo)]
    paths = subprocess.check_output(
        [*git, "ls-tree", "-r", "--name-only", REVISION, "packages", "plugins"], text=True
    ).splitlines()
    files = []
    for path in paths:
        if Path(path).name == "SKILL.md":
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(subprocess.check_output([*git, "show", f"{REVISION}:{path}"]))
            files.append(target)
    return files


def locator(chunk: Chunk, root: Path) -> str:
    meta = chunk.metadata
    path = meta.source_file.relative_to(root).as_posix()
    return f"{path}:{meta.start_line}-{meta.end_line}#{chunk.content_hash[:12]}"


async def compare_probes(comp: Components, root: Path, count: int) -> None:
    # A full pool, with room for every unordered pair on this small corpus.
    candidates, coverage = await DedupScanner(comp.storage).scan_with_coverage(
        threshold=CUTOFF, max_scan=count, limit=count * count
    )
    if coverage.probed != count or coverage.eligible != count:
        raise ValueError(f"Incomplete vector coverage: {coverage}")
    chunks = (await comp.storage.list_visible_chunks_by_id(count, after=None)).chunks
    locations = {chunk.id: locator(chunk, root) for chunk in chunks}
    if len(set(locations.values())) != count:
        raise ValueError("Source spans and body hashes do not uniquely identify this corpus")

    # Replay the pre-#2470 probe against the same neighbour index, which holds
    # the vectors of retrieval_content. Union both probe directions.
    bare = await comp.embedder.embed_texts([chunk.content for chunk in chunks])
    body_vectors = {chunk.id: vector for chunk, vector in zip(chunks, bare, strict=True)}
    old = set()
    for chunk in chunks:
        neighbours = await comp.storage.dense_search(
            body_vectors[chunk.id], top_k=6, project_context_root=chunk.metadata.project_root
        )
        for hit in neighbours:
            if (
                hit.score >= CUTOFF
                and hit.chunk.content_hash != chunk.content_hash
                and not same_source_read_only(chunk, hit.chunk)
            ):
                old.add(frozenset((chunk.id, hit.chunk.id)))

    rows = []
    stored = set()
    for pair in candidates:
        a, b = pair.chunk_a, pair.chunk_b
        if a.content_hash == b.content_hash:
            continue
        key = frozenset((a.id, b.id))
        stored.add(key)
        if key in old:
            continue
        # Remove context from both sides to distinguish prefix effects
        # from similarity already present in the two bodies.
        distance = dist(body_vectors[a.id], body_vectors[b.id])
        left, right = sorted((locations[a.id], locations[b.id]))
        rows.append(
            (
                left,
                right,
                pair.score,
                1 / (1 + distance),
                a.metadata.heading_hierarchy == b.metadata.heading_hierarchy,
                a.metadata.retrieval_context == b.metadata.retrieval_context,
            )
        )

    print(
        f"{count} chunks, {len(stored)} stored pairs, "
        f"{len(stored & old)} in both, {len(old - stored)} old-only, {len(rows)} stored-only",
        file=sys.stderr,
    )
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["left", "right", "stored_score", "body_score", "same_heading", "same_context"])
    writer.writerows(sorted(rows))


async def review(root: Path) -> None:
    files = copy_corpus(root)
    config = Mem2MemConfig.without_environment(
        storage={"sqlite_path": root / "skills.db"},
        indexing={"memory_dirs": [root]},
        embedding={"provider": "onnx", "model": E5_MODEL, "threads": 2},
    )
    comp = await create_components(config, load_ambient_config=False, entity_backfill=False)
    try:
        count = 0
        for path in files:
            stats = await comp.index_engine.index_file(path)
            if stats.errors or not stats.indexed_chunks:
                raise ValueError(f"Could not index {path.relative_to(root)}: {stats}")
            count += stats.indexed_chunks

        print(f"Indexed {len(files)} skill files", file=sys.stderr)
        await compare_probes(comp, root, count)
    finally:
        await close_components(comp)


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        asyncio.run(review(Path(tmp).resolve()))
