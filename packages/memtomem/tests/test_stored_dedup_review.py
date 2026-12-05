"""Check the candidate population for the E5 review without loading model weights."""

import csv
from pathlib import Path

import pytest

from memtomem.models import Chunk, ChunkMetadata


@pytest.mark.asyncio
async def test_stored_only_excludes_reverse_body_hits_and_every_equal_hash_pair(
    components, tmp_path, monkeypatch, capsys
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "tools/retrieval-eval"))
    from review_stored_dedup import compare_probes

    def vector(x):
        return [x] + [0.0] * (components.config.embedding.dimension - 1)

    # Only bravo's bare probe finds the other two distinct bodies. Alpha and
    # charlie occupy the same source lines. The exact phase pairs the oldest
    # copy with each other copy, leaving the two newer ones for the near phase.
    chunks = [
        Chunk(
            content=text,
            metadata=ChunkMetadata(source_file=tmp_path / name, start_line=1, end_line=1),
            embedding=vector(x),
        )
        for name, text, x in [
            ("a", "alpha", 0.0),
            ("b", "bravo", 0.01),
            ("a", "charlie", 0.02),
            ("d", "copy", 2.0),
            ("e", "copy", 2.0),
            ("f", "copy", 2.0),
        ]
    ]
    await components.storage.upsert_chunks(chunks)

    async def embed_bodies(texts):
        positions = {"alpha": 0.5, "bravo": 0.0, "charlie": 0.6, "copy": 2.0}
        return [vector(positions[text]) for text in texts]

    monkeypatch.setattr(components.embedder, "embed_texts", embed_bodies)
    await compare_probes(components, tmp_path, len(chunks))
    output = capsys.readouterr()
    assert "3 stored pairs, 2 in both, 0 old-only, 1 stored-only" in output.err
    (row,) = csv.DictReader(output.out.splitlines())
    assert row["left"] == f"a:1-1#{chunks[0].content_hash[:12]}"
    assert row["right"] == f"a:1-1#{chunks[2].content_hash[:12]}"
    assert float(row["stored_score"]) == pytest.approx(1 / 1.02)
    assert float(row["body_score"]) == pytest.approx(1 / 1.1)
