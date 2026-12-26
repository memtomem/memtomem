"""Reference answers from the Python package, for `tests/parity.rs`.

    reference.py texts OUT
    reference.py embed SETTINGS query|probe|document TEXTS OUT
    reference.py score MODEL PAIRS OUT
    reference.py pairs TEXTS OUT
    reference.py foreign TEXTS OUT
    reference.py fingerprints SETTINGS-LIST OUT
"""

import asyncio
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]


def lines(path):
    # Not `splitlines`: a text may hold U+2028 or U+0085.
    text = Path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.split("\n") if line]


def dump(path, items):
    Path(path).write_text("".join(json.dumps(item) + "\n" for item in items))


def floats(path, rows):
    import numpy

    numpy.asarray(rows, dtype=numpy.float32).tofile(path)


def texts():
    """About 2,400 texts: prose and code in Korean and English, emoji, control characters, texts
    over every model's limit, and shapes that trip tokenizers."""
    rnd = random.Random(7)
    pool = []
    for pattern in (
        "docs/**/*.md",
        "README*.md",
        "packages/memtomem/src/memtomem/**/*.py",
        "examples/**/*.md",
    ):
        for file in sorted(ROOT.glob(pattern)):
            parts = re.split(r"\n\s*\n", file.read_text(encoding="utf-8", errors="ignore"))
            pool += [part for part in parts if part.strip()]
    korean = [p for p in pool if re.search("[가-힣]", p)]
    english = [p for p in pool if not re.search("[가-힣]", p)]
    out = rnd.sample(korean, 700) + rnd.sample(english, 900)
    for part in rnd.sample(korean, 200) + rnd.sample(english, 200):
        words = part.split()
        out.append(" ".join(rnd.sample(words, min(len(words), rnd.randint(1, 8)))))
    symbols = "😀🎉👩‍👩‍👧🇰🇷❤️🧪𝔘𝔫𝔦𝔠𝔬𝔡𝔢ﷺ½①ｶﾞ가\u1100\u1161\u0301éабвλόγος ʼ abc 가나 \n\t"
    for _ in range(150):
        out.append("".join(rnd.choice(symbols) for _ in range(rnd.randint(1, 60))))
    odd = [0x200B, 0x200D, 0xFEFF, 0xA0, 0x3000, 0x2028]
    ranges = [(1, 31), (32, 126), (0x80, 0x9F), (0xAC00, 0xD7A3), (0x4E00, 0x9FFF)]
    ranges += [(0x600, 0x6FF), (0xE000, 0xE0FF), (0x370, 0x3FF), (0x1F600, 0x1F64F)]
    for _ in range(150):
        codes = [rnd.choice([*odd, *(rnd.randint(*r) for r in ranges)]) for _ in range(80)]
        out.append("".join(map(chr, codes[: rnd.randint(1, 80)])))
    for _ in range(60):
        out.append(" ".join(rnd.sample(pool, 60))[: rnd.randint(2000, 9000)])
    out += ["a", "가", " x ", "\0abc", "<s></s><pad><mask>", "[CLS] [SEP] [MASK]", "query: query: "]
    out += ["a" * 3000, "가" * 1500, "🙂" * 700, "\n" * 50 + "x", "x" + " " * 3000 + "y", "\ufffd"]
    return [text for text in out if text.strip()]


def pairs(items):
    """Queries with 20 documents each, some of them over the limit on both sides."""
    rnd = random.Random(11)
    out = []
    for _ in range(24):
        out.append({"query": rnd.choice(items)[:200], "documents": rnd.sample(items, 20)})
    long = [text for text in items if len(text) > 2500]
    for _ in range(3 if long else 0):
        documents = rnd.sample(long, min(6, len(long)))
        out.append({"query": rnd.choice(long), "documents": documents})
    return out


async def embed(settings, role, items):
    from memtomem.config import EmbeddingConfig
    from memtomem.embedding.factory import create_embedder

    embedder = create_embedder(EmbeddingConfig(**settings))
    try:
        if role == "document":
            return await embedder.embed_texts(items)
        one = embedder.embed_query if role == "query" else embedder.embed_probe
        return [await one(item) for item in items]
    finally:
        await embedder.close()


def score(model, items):
    from memtomem.config import RerankConfig
    from memtomem.search.reranker.fastembed import FastEmbedReranker

    reranker = FastEmbedReranker(RerankConfig(enabled=True, model=model))
    return [s for item in items for s in reranker._rerank_sync(item["query"], item["documents"])]


def main():
    match sys.argv[1:]:
        case ["texts", out]:
            dump(out, texts())
        case ["pairs", source, out]:
            dump(out, pairs(lines(source)))
        case ["embed", settings, role, source, out]:
            floats(out, asyncio.run(embed(json.loads(settings), role, lines(source))))
        case ["score", model, source, out]:
            floats(out, score(model, lines(source)))
        case ["foreign", source, out]:
            from memtomem.search.reranker.language import _has_foreign_text

            dump(out, [_has_foreign_text(text) for text in lines(source)])
        case ["fingerprints", settings, out]:
            from memtomem.config import EmbeddingConfig, embedding_policy_fingerprint

            configs = [EmbeddingConfig(**item) for item in json.loads(settings)]
            dump(out, [embedding_policy_fingerprint(config) for config in configs])
        case _:
            sys.exit(__doc__)


main()
