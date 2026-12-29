"""One-off experiment, not for main: how fast do two models embed real document chunks?

Rounds alternate between the models, so a busy moment on the machine hits both.
"""

import asyncio
import json
import statistics
import time
from pathlib import Path

from platform_check import HERE, SMALL, runtime_facts

from memtomem.config import EmbeddingConfig
from memtomem.embedding.onnx import OnnxEmbedder

E5 = "multilingual-e5-small"
ROUNDS = 4


def chunks(folder: str, count: int) -> list[str]:
    """Paragraphs of the public guides, joined up to 700 characters."""
    found: list[str] = []
    for path in sorted((HERE.parents[1] / "docs" / folder).glob("*.md")):
        piece = ""
        for paragraph in path.read_text(encoding="utf-8").split("\n\n"):
            if piece and len(piece) + len(paragraph) > 700:
                found.append(piece)
                piece = ""
            piece = (piece + "\n\n" + paragraph).strip()[:700]
    step = len(found) // count
    return found[::step][:count]


def processor() -> str:
    info = Path("/proc/cpuinfo")
    if info.exists():
        for line in info.read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    return runtime_facts()["processor"]


async def main() -> None:
    texts = chunks("guides", 80)
    assert len(texts) == 80
    facts = runtime_facts()
    features = facts["cpu_features"]
    print("cpu:", processor(), "| VNNI:", any("VNNI" in name for name in features),
          "| AVX512:", "AVX512F" in features, "| onnxruntime", facts["onnxruntime"])  # fmt: skip
    for label, options in (
        ("defaults", {}),
        ("2 threads", {"threads": 2}),
        ("4 threads", {"threads": 4}),
    ):
        times: dict[str, list[float]] = {SMALL: [], E5: []}
        embedders = {
            name: OnnxEmbedder(EmbeddingConfig(provider="onnx", model=name, **options))
            for name in times
        }
        for embedder in embedders.values():
            await embedder.embed_texts(texts[:8])
        for number in range(ROUNDS):
            for name in list(times)[:: 1 if number % 2 else -1]:
                started = time.perf_counter()
                await embedders[name].embed_texts(texts)
                times[name].append(time.perf_counter() - started)
        for embedder in embedders.values():
            await embedder.close()
        ratios = [small / e5 for small, e5 in zip(times[SMALL], times[E5], strict=True)]
        rate = {name: round(len(texts) / statistics.median(t), 1) for name, t in times.items()}
        print(json.dumps({"setting": label, "chunks_per_s": rate,
              "small_time_over_e5": round(statistics.median(ratios), 2),
              "each_round": [round(r, 2) for r in ratios]}))  # fmt: skip


asyncio.run(main())
