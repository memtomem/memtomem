"""Does memtomem-embed-small give the same vectors on another platform?

``embed`` runs on the platform under test and writes one ``<cell>.npz``. ``compare`` holds
the files against a reference made the same way elsewhere, and is where the limits live.
``latency`` times queries on a quiet machine. The fixture measures drift between platforms;
it says nothing about search quality.
"""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import random
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "platform-fixture.json"
SMALL = "memtomem-embed-small"
DIMENSION = 384
TOKEN_LIMIT = 512
REAL_TESTS = {
    "test_real_model_vectors_do_not_depend_on_the_batch",
    "test_real_model_finds_a_note_by_meaning",
}

# A cell is named <lane>-<system>-<machine>, and has to be what its name says.
REFERENCE = "reference-macos-arm64"
REQUIRED = [
    "fresh-linux-x86_64",
    "fresh-windows-x86_64",
    "fresh-macos-arm64",
    "locked-linux-x86_64",
    "locked-windows-x86_64",
    "locked-macos-arm64",
    "oldest-linux-x86_64",
    "oldest-windows-x86_64",
]
OPTIONAL = ["fresh-linux-arm64", "fresh-macos-x86_64"]
SYSTEMS = {"linux": "Linux", "windows": "Windows", "macos": "Darwin"}
OLDEST_ONNXRUNTIME = "1.23.0"

# Fixed before the first CI run; a cell over any of them fails the comparison.
MAX_DISTANCE = 0.002
MAX_MEAN_DISTANCE = 0.001
MIN_SAME_TOP = 118


def load_fixture() -> tuple[dict, str]:
    raw = FIXTURE.read_bytes().replace(b"\r\n", b"\n")
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def runtime_facts() -> dict:
    import fastembed
    import memtomem
    import onnxruntime
    import tokenizers

    try:
        from numpy._core._multiarray_umath import __cpu_features__ as features
    except ImportError:
        features = {}
    return {
        "system": platform.system(),
        "machine": platform.machine().lower().replace("amd64", "x86_64").replace("aarch64", "arm64"),
        "python": platform.python_version(),
        "processor": platform.processor(),
        "cpu_features": sorted(name for name, present in features.items() if present),
        "onnxruntime": onnxruntime.__version__,
        "fastembed": fastembed.__version__,
        "tokenizers": tokenizers.__version__,
        "numpy": np.__version__,
        "memtomem_from": "checkout" if HERE.parents[1] in Path(memtomem.__file__).resolve().parents
        and "site-packages" not in Path(memtomem.__file__).parts
        else "installed",
    }  # fmt: skip


def locked_onnxruntime() -> str:
    packages = tomllib.loads((HERE.parents[1] / "uv.lock").read_text(encoding="utf-8"))["package"]
    [version] = {entry["version"] for entry in packages if entry["name"] == "onnxruntime"}
    return version


def check_environment(cell: str, facts: dict) -> None:
    """A cell that ran in another environment than its name says is not evidence."""
    lane, system, machine = cell.split("-")
    wanted = {
        "system": SYSTEMS[system],
        "machine": machine,
        "memtomem_from": "checkout" if lane in ("locked", "reference") else "installed",
    }
    if lane == "oldest":
        wanted["onnxruntime"] = OLDEST_ONNXRUNTIME
    elif lane != "fresh":
        wanted["onnxruntime"] = locked_onnxruntime()
    wrong = {key: (value, facts[key]) for key, value in wanted.items() if facts[key] != value}
    if wrong:
        raise ValueError(f"not the expected environment (expected, found): {wrong}")


def check_vectors(passages: np.ndarray, queries: np.ndarray, fixture: dict) -> None:
    for name, rows in (("passages", passages), ("queries", queries)):
        if rows.shape != (len(fixture[name]), DIMENSION):
            raise ValueError(f"{name} have shape {rows.shape}")
        # Also false for NaN, infinity and a zero vector.
        if not (np.abs(np.linalg.norm(rows, axis=1) - 1) < 1e-4).all():
            raise ValueError(f"{name} hold a vector that is not of length 1")


def make_embedder(model: str, threads: int):
    from memtomem.config import EmbeddingConfig
    from memtomem.embedding.onnx import OnnxEmbedder

    return OnnxEmbedder(EmbeddingConfig(provider="onnx", model=model, threads=threads))


def passage_of(tokens: int, snapshot: Path) -> str:
    """A passage that is exactly *tokens* long with its role prefix and special tokens."""
    from memtomem.embedding.memtomem_small import DOCUMENT_PREFIX
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(str(snapshot / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    for words in range(1, tokens):
        text = " ".join(["note"] * words)
        if len(tokenizer.encode(DOCUMENT_PREFIX + text).ids) == tokens:
            return text
    raise SystemExit(f"FAIL: no test passage of {tokens} tokens")


async def check_token_limit(embedder, snapshot: Path) -> None:
    from memtomem.errors import EmbeddingError

    await embedder.embed_texts([passage_of(TOKEN_LIMIT, snapshot)])
    try:
        await embedder.embed_texts([passage_of(TOKEN_LIMIT + 1, snapshot)])
    except EmbeddingError as exc:
        if f"input exceeds {TOKEN_LIMIT} tokens" not in str(exc):
            raise
    else:
        raise SystemExit(f"FAIL: a passage of {TOKEN_LIMIT + 1} tokens was accepted")


async def embed(args: argparse.Namespace) -> None:
    from memtomem.embedding import memtomem_small as small

    facts = runtime_facts()
    print(json.dumps(facts, indent=1))
    check_environment(args.cell, facts)
    fixture, digest = load_fixture()
    started = time.perf_counter()
    snapshot = small.memtomem_small_snapshot("")
    print(f"model files ready after {time.perf_counter() - started:.1f} s")
    embedder = make_embedder(SMALL, 4)
    try:
        await check_token_limit(embedder, snapshot)
        passages = await embedder.embed_texts([row["text"] for row in fixture["passages"]])
        queries, times = [], []
        for row in fixture["queries"]:
            started = time.perf_counter()
            queries.append(await embedder.embed_query(row["text"]))
            times.append((time.perf_counter() - started) * 1000)
    finally:
        await embedder.close()
    passages = np.array(passages, dtype=np.float32)
    queries = np.array(queries, dtype=np.float32)
    check_vectors(passages, queries, fixture)
    p50, p95 = np.percentile(times, [50, 95])
    meta = {
        "cell": args.cell,
        "commit": os.environ.get("GITHUB_SHA", ""),
        "run": os.environ.get("GITHUB_RUN_ID", ""),
        "fixture_sha256": digest,
        "model_sha256": small.MEMTOMEM_SMALL_SHA256,
        "facts": facts,
        "query_ms": {"p50": float(p50), "p95": float(p95)},
    }
    args.output.mkdir(parents=True, exist_ok=True)
    np.savez(
        args.output / f"{args.cell}.npz",
        passages=passages,
        queries=queries,
        meta=json.dumps(meta),
    )
    if args.github_env:
        with args.github_env.open("a", encoding="utf-8") as env:
            env.write(f"MEMTOMEM_TEST_REAL_SMALL_MODEL={snapshot}\n")
    print(f"PASS {args.cell}: token limit, {len(passages)} passages, {len(queries)} queries;"
          f" query p50 {p50:.1f} ms, p95 {p95:.1f} ms (not a limit here)")  # fmt: skip


def check_junit(args: argparse.Namespace) -> None:
    """Pytest exits 0 when the opt-in tests are skipped, so read what really ran."""
    cases = list(ET.parse(args.file).getroot().iter("testcase"))
    bad = ("skipped", "failure", "error")
    passed = [case.get("name") for case in cases if not any(child.tag in bad for child in case)]
    if len(cases) != len(REAL_TESTS) or set(passed) != REAL_TESTS:
        raise SystemExit(
            f"FAIL: expected {sorted(REAL_TESTS)} to pass, got {passed} of {len(cases)}"
        )
    print("PASS: both real-model tests ran")


def read_result(path: Path, digest: str, fixture: dict) -> tuple[np.ndarray, np.ndarray, dict]:
    from memtomem.embedding.memtomem_small import MEMTOMEM_SMALL_SHA256

    with np.load(path) as data:
        passages, queries = (data[name].astype(np.float64) for name in ("passages", "queries"))
        meta = json.loads(str(data["meta"]))
    if meta["cell"] != path.stem:
        raise ValueError(f"holds cell {meta['cell']}")
    check_environment(meta["cell"], meta["facts"])
    if meta["fixture_sha256"] != digest:
        raise ValueError("made from another fixture")
    if meta["model_sha256"] != MEMTOMEM_SMALL_SHA256:
        raise ValueError("made with other model files")
    check_vectors(passages, queries, fixture)
    # The stored float32 rows are not exactly of length 1.
    passages /= np.linalg.norm(passages, axis=1, keepdims=True)
    queries /= np.linalg.norm(queries, axis=1, keepdims=True)
    return passages, queries, meta


def drift(reference: tuple, result: tuple) -> dict:
    """How far *result* moved, and whether its queries still find the same notes.

    Its queries are ranked over the reference passages: an index made on one machine and
    searched on another.
    """
    distance = np.concatenate(
        [1 - (a * b).sum(axis=1) for a, b in zip(reference[:2], result[:2], strict=True)]
    )
    # argmax takes the first of equal scores, so a tie goes to the same passage every time.
    before = (reference[1] @ reference[0].T).argmax(axis=1)
    after = (result[1] @ reference[0].T).argmax(axis=1)
    return {
        "max": float(distance.max()),
        "mean": float(distance.mean()),
        "same_top": int((before == after).sum()),
    }


def within_limits(numbers: dict) -> bool:
    return (
        numbers["max"] <= MAX_DISTANCE
        and numbers["mean"] <= MAX_MEAN_DISTANCE
        and numbers["same_top"] >= MIN_SAME_TOP
    )


def compare(args: argparse.Namespace) -> None:
    fixture, digest = load_fixture()
    if args.reference.stem != REFERENCE:
        raise SystemExit(f"FAIL: the reference has to be {REFERENCE}.npz")
    reference = read_result(args.reference, digest, fixture)
    print("reference sha256", hashlib.sha256(args.reference.read_bytes()).hexdigest())
    paths = sorted(args.results.rglob("*.npz"))
    cells = [path.stem for path in paths]
    failures = [f"unexpected cell {cell}" for cell in {*cells} - {*REQUIRED, *OPTIONAL}]
    failures += [f"{cell} has several results" for cell in {*cells} if cells.count(cell) > 1]
    failures += [f"{cell} has no result" for cell in REQUIRED if cell not in cells]
    runs = set()
    for path in paths:
        if path.stem not in {*REQUIRED, *OPTIONAL}:
            continue
        try:
            result = read_result(path, digest, fixture)
        except (KeyError, ValueError) as exc:
            failures.append(f"{path.stem}: {exc}")
            continue
        numbers, meta = drift(reference, result), result[2]
        runs.add(meta["run"])
        if meta["commit"] != args.commit or not meta["run"]:
            failures.append(f"{path.stem} is not from a CI run of {args.commit}")
        if not within_limits(numbers):
            failures.append(f"{path.stem} is over a limit")
        print(
            f"{path.stem}: distance max {numbers['max']:.6f} mean {numbers['mean']:.6f},"
            f" same top result {numbers['same_top']}/{len(fixture['queries'])},"
            f" onnxruntime {meta['facts']['onnxruntime']},"
            f" query p95 {meta['query_ms']['p95']:.1f} ms"
        )
    if len(runs) > 1:
        failures.append(f"results of several runs: {sorted(runs)}")
    if failures:
        raise SystemExit("\n".join(f"FAIL {failure}" for failure in sorted(failures)))
    untested = [cell for cell in OPTIONAL if cell not in cells]
    print("PASS" + (f", not tested: {', '.join(untested)}" if untested else ""))


async def latency(args: argparse.Namespace) -> None:
    fixture, _ = load_fixture()
    texts = [row["text"] for row in fixture["queries"]]
    random.Random(0).shuffle(texts)
    embedder = make_embedder(args.model, 4)
    passes = []
    try:
        started = time.perf_counter()
        await embedder.embed_query(texts[0])
        load = time.perf_counter() - started
        for text in texts[:30]:
            await embedder.embed_query(text)
        for _ in range(5):
            times = []
            for text in texts:
                started = time.perf_counter()
                await embedder.embed_query(text)
                times.append((time.perf_counter() - started) * 1000)
            passes.append(times)
    finally:
        await embedder.close()
    each = [float(np.percentile(times, 95)) for times in passes]
    p50, p95 = np.percentile(np.concatenate(passes), [50, 95])
    report = {
        "model": args.model,
        "facts": runtime_facts(),
        "first_query_s": round(load, 2),
        "p50_ms": round(float(p50), 2),
        "p95_ms": round(float(p95), 2),
        "p95_ms_of_each_pass": [round(value, 2) for value in each],
        # A machine busy with something else, not a slow model.
        "void": max(each) > 1.5 * min(each),
    }
    print(json.dumps(report, indent=1))
    if report["void"]:
        raise SystemExit("VOID: the passes differ too much. Close other programs and run it again.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    command = commands.add_parser("embed")
    command.add_argument("--cell", required=True, choices=[REFERENCE, *REQUIRED, *OPTIONAL])
    command.add_argument("--output", type=Path, required=True)
    command.add_argument("--github-env", type=Path)
    command.set_defaults(run=embed)
    command = commands.add_parser("junit")
    command.add_argument("file", type=Path)
    command.set_defaults(run=check_junit)
    command = commands.add_parser("compare")
    command.add_argument("--reference", type=Path, required=True)
    command.add_argument("--results", type=Path, required=True)
    command.add_argument("--commit", required=True, help="full id of the commit CI ran on")
    command.set_defaults(run=compare)
    command = commands.add_parser("latency")
    command.add_argument("--model", default=SMALL)
    command.set_defaults(run=latency)
    args = parser.parse_args()
    outcome = args.run(args)
    if asyncio.iscoroutine(outcome):
        asyncio.run(outcome)


if __name__ == "__main__":
    sys.exit(main())
