"""Guard the labelled ingress pairs without downloading either ONNX model."""

import json
from pathlib import Path

import pytest

from memtomem.chunking.markdown import MarkdownChunker


@pytest.fixture
def calibration(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "tools/retrieval-eval"))
    import measure_mem_add

    return measure_mem_add


def test_ingress_pairs_keep_heading_and_timestamp(calibration):
    groups = json.loads(calibration.FIXTURE.read_text(encoding="utf-8"))
    assert set(calibration.EDITS) == {group["id"] for group in groups}
    for group in groups:
        cases = calibration.entries(group)
        assert len(set(cases.values())) == len(cases) == 9
        original = cases["identical"]
        assert cases["later"] == original.replace(calibration.START, calibration.LATER)
        title = group["heading"]
        alternate, _, _ = calibration.EDITS[group["id"]]
        assert cases["retitled"] == cases["later"].replace(f"## {title}", f"## {alternate}")
        before, after = cases["later"].split(), cases["one_word"].split()
        assert sum(a != b for a, b in zip(before, after, strict=True)) == 1
        for label, block in cases.items():
            (chunk,) = MarkdownChunker().chunk_file(Path("inbox.md"), block)
            assert f"## {alternate if label == 'retitled' else title}" in chunk.retrieval_content
            assert "> created: " in chunk.retrieval_content
            assert len(block.split("\n\n", 2)[2].strip()) > 20


@pytest.mark.parametrize("keep_heading", [True, False])
def test_repost_checks_the_whole_body(calibration, keep_heading):
    from memtomem.server.tools.memory_crud import _matches_entry_body

    body = "> A quoted paragraph.\n\nThe next paragraph stays in the comparison."
    stored = calibration.entry("Original title", body).strip()
    if not keep_heading:
        stored = stored.partition("\n\n")[2]
    assert _matches_entry_body(stored, body)
    assert not _matches_entry_body(stored, body.split("\n\n")[1])
    assert not _matches_entry_body(stored + " More.", body)
    assert not _matches_entry_body(stored.replace("created:", "comment:"), body)
