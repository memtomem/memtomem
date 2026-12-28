"""``tools/cpu-embedding/platform_check.py`` must not pass a platform it did not test."""

from __future__ import annotations

import importlib.util
import json
from argparse import Namespace
from pathlib import Path
from types import ModuleType

import pytest

np = pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "platform_check", ROOT / "tools/cpu-embedding/platform_check.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _unit(rows):
    return rows / np.linalg.norm(rows, axis=1, keepdims=True)


def _facts(tool: ModuleType, cell: str) -> dict[str, str]:
    lane, system, machine = cell.split("-")
    runtime = {"fresh": "9.9.9", "oldest": "1.23.0"}.get(lane) or tool.locked_onnxruntime()
    return {
        "system": {"linux": "Linux", "windows": "Windows", "macos": "Darwin"}[system],
        "machine": machine,
        "memtomem_from": "installed" if lane in ("fresh", "oldest") else "checkout",
        "onnxruntime": runtime,
    }


@pytest.fixture
def write(tool: ModuleType, tmp_path: Path):
    """Write one result file; the queries lie next to their own passage."""
    from memtomem.embedding.memtomem_small import MEMTOMEM_SMALL_SHA256

    rng = np.random.default_rng(0)
    passages = _unit(rng.normal(size=(60, 384)))
    queries = _unit(np.repeat(passages, 2, axis=0) + 0.01 * rng.normal(size=(120, 384)))

    def write(cell: str, *, folder: str = "results", change=None, **meta) -> Path:
        data = {"passages": passages.copy(), "queries": queries.copy()}
        if change:
            change(data)
        meta = {
            "cell": cell,
            "commit": "c1",
            "run": "7",
            "fixture_sha256": tool.load_fixture()[1],
            "model_sha256": MEMTOMEM_SMALL_SHA256,
            "facts": _facts(tool, cell),
            "query_ms": {"p95": 1.0},
            **meta,
        }
        path = tmp_path / folder / f"{cell}.npz"
        path.parent.mkdir(exist_ok=True)
        np.savez(path, meta=json.dumps(meta), **data)
        return path

    return write


@pytest.fixture
def compare(tool: ModuleType, write, tmp_path: Path):
    """Compare a full set of results; returns the failures, one per line."""
    reference = write(tool.REFERENCE, folder="reference")
    for cell in tool.REQUIRED:
        write(cell)

    def compare(reference: Path = reference) -> str:
        args = Namespace(reference=reference, results=tmp_path / "results", commit="c1")
        try:
            tool.compare(args)
        except SystemExit as exc:
            return str(exc)
        return ""

    return compare


CELL = "fresh-windows-x86_64"


def test_the_fixture_has_the_size_the_limits_were_set_for(tool: ModuleType) -> None:
    fixture, _ = tool.load_fixture()
    rows = fixture["passages"] + fixture["queries"]
    assert (len(fixture["passages"]), len(fixture["queries"])) == (60, 120)
    assert len({row["id"] for row in rows}) == len({row["text"] for row in rows}) == 180


def test_the_workflow_runs_exactly_the_cells_the_comparison_knows(tool: ModuleType) -> None:
    yaml = pytest.importorskip("yaml")
    text = (ROOT / ".github/workflows/cpu-onnx-smoke.yml").read_text(encoding="utf-8")
    cells = yaml.safe_load(text)["jobs"]["small"]["strategy"]["matrix"]["include"]
    assert sorted(cell["cell"] for cell in cells) == sorted(tool.REQUIRED + tool.OPTIONAL)
    assert all(cell["cell"].startswith(cell["lane"] + "-") for cell in cells)
    assert f"onnxruntime=={tool.OLDEST_ONNXRUNTIME}\n" in text


def test_equal_vectors_pass_and_a_missing_optional_cell_is_named(tool, compare, capsys) -> None:
    assert compare() == ""
    assert f"PASS, not tested: {', '.join(tool.OPTIONAL)}\n" in capsys.readouterr().out


def test_missing_unknown_and_repeated_cells_fail(write, compare, tmp_path: Path) -> None:
    path = write(CELL)
    (tmp_path / "results/again").mkdir()
    copy = tmp_path / "results/again" / path.name
    copy.write_bytes(path.read_bytes())
    assert compare() == f"FAIL {CELL} has several results"
    copy.unlink()
    path.rename(path.with_name("other.npz"))
    assert compare() == f"FAIL {CELL} has no result\nFAIL unexpected cell other"


def test_a_result_cannot_be_its_own_reference(write, compare) -> None:
    assert "the reference has to be" in compare(write(CELL))


def _move(name: str, rows, amount: float):
    """Turn *rows* so that each is *amount* cosine distance from where it was."""

    def change(data) -> None:
        for row in rows:
            vector = data[name][row]
            side = np.roll(vector, 1)
            side = side - (side @ vector) * vector
            side /= np.linalg.norm(side)
            data[name][row] = (1 - amount) * vector + np.sqrt(1 - (1 - amount) ** 2) * side

    return change


@pytest.mark.parametrize(
    ("change", "ok"),
    [
        (_move("passages", [3], 0.0019), True),
        (_move("passages", [3], 0.0021), False),
        (_move("queries", range(120), 0.0012), True),
        (_move("queries", range(120), 0.0017), False),
    ],
    ids=["one-under", "one-over", "mean-under", "mean-over"],
)
def test_each_distance_limit_can_fail(write, compare, change, ok: bool) -> None:
    write(CELL, change=change)
    assert compare() == ("" if ok else f"FAIL {CELL} is over a limit")


def _drift(tool: ModuleType, write, change) -> dict:
    fixture, digest = tool.load_fixture()
    reference = tool.read_result(write(tool.REFERENCE), digest, fixture)
    return tool.drift(reference, tool.read_result(write(CELL, change=change), digest, fixture))


@pytest.mark.parametrize(("swapped", "within"), [(2, True), (3, False)])
def test_changed_top_results_are_counted(tool, write, swapped: int, within: bool) -> None:
    def change(data) -> None:
        data["queries"][:swapped] = data["queries"][100]

    same = _drift(tool, write, change)["same_top"]
    assert same == 120 - swapped
    assert tool.within_limits({"max": 0, "mean": 0, "same_top": same}) is within


def test_queries_are_ranked_over_the_reference_passages(tool, write) -> None:
    def change(data) -> None:
        data["passages"] = data["passages"][::-1]

    numbers = _drift(tool, write, change)
    assert numbers["same_top"] == 120 and numbers["max"] > 0.5


def test_a_small_error_in_length_is_not_distance(tool, write) -> None:
    def change(data) -> None:
        data["queries"] *= 1 - 5e-5

    assert _drift(tool, write, change)["max"] < 1e-9


def _set(name: str, value):
    def change(data) -> None:
        data[name][5] = value

    return change


def _scale(data) -> None:
    data["queries"][5] *= 1.001


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"change": _set("queries", 0.0)}, "not of length 1"),
        ({"change": _set("passages", np.nan)}, "not of length 1"),
        ({"change": _scale}, "not of length 1"),
        ({"change": lambda data: data.update(queries=data["queries"][:119])}, "have shape"),
        ({"fixture_sha256": "old"}, "another fixture"),
        ({"model_sha256": {}}, "other model files"),
        ({"commit": "c2"}, "not from a CI run of c1"),
        ({"run": "8"}, "results of several runs"),
        ({"run": ""}, "not from a CI run"),
    ],
    ids=["zero", "nan", "long", "short", "fixture", "model", "commit", "run", "no-run"],
)
def test_a_result_that_is_not_evidence_fails(write, compare, result, reason: str) -> None:
    write(CELL, **result)
    assert reason in compare()


def test_a_result_under_another_name_fails(write, compare) -> None:
    path = write(CELL)
    path.replace(path.with_name("fresh-linux-x86_64.npz"))
    write(CELL)
    assert compare() == f"FAIL fresh-linux-x86_64: holds cell {CELL}"


@pytest.mark.parametrize("cell", ["locked-linux-x86_64", "oldest-linux-x86_64"])
@pytest.mark.parametrize("fact", ["system", "machine", "memtomem_from", "onnxruntime"])
def test_the_wrong_environment_is_refused(tool, write, compare, cell: str, fact: str) -> None:
    facts = _facts(tool, cell)
    tool.check_environment(cell, facts)
    write(cell, facts={**facts, fact: "other"})
    assert f"FAIL {cell}: not the expected environment" in compare()


async def test_embed_refuses_unusable_vectors(tool, tmp_path: Path, monkeypatch) -> None:
    from memtomem.embedding import memtomem_small

    class Embedder:
        async def embed_texts(self, texts):
            return [[2.0] + [0.0] * 383 for _ in texts]

        async def embed_query(self, text):
            return [1.0] + [0.0] * 383

        async def close(self) -> None:
            pass

    async def no_check(*_args) -> None:
        pass

    monkeypatch.setattr(tool, "runtime_facts", lambda: _facts(tool, CELL))
    monkeypatch.setattr(tool, "make_embedder", lambda *_args: Embedder())
    monkeypatch.setattr(tool, "check_token_limit", no_check)
    monkeypatch.setattr(memtomem_small, "memtomem_small_snapshot", lambda _path: tmp_path)
    with pytest.raises(ValueError, match="passages hold a vector that is not of length 1"):
        await tool.embed(Namespace(cell=CELL, output=tmp_path / "out", github_env=None))
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("inner", "count", "accepted"),
    [("", 2, True), ("<skipped/>", 2, False), ("<failure/>", 2, False), ("", 1, False)],
)
def test_skipped_real_model_tests_do_not_count(
    tool: ModuleType, tmp_path: Path, inner: str, count: int, accepted: bool
) -> None:
    names = sorted(tool.REAL_TESTS)[:count]
    cases = "".join(f'<testcase name="{name}">{inner}</testcase>' for name in names)
    file = tmp_path / "junit.xml"
    file.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
    if accepted:
        tool.check_junit(Namespace(file=file))
    else:
        with pytest.raises(SystemExit, match="FAIL"):
            tool.check_junit(Namespace(file=file))
