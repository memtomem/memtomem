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
            "fixture_sha256": tool.load_fixture()[1],
            "model_sha256": MEMTOMEM_SMALL_SHA256,
            "facts": {"onnxruntime": "1", "system": "Linux", "machine": "x86_64"},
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
    reference = write("reference", folder="reference")

    def compare(required=("a",), optional=()) -> int:
        try:
            tool.compare(
                Namespace(
                    reference=reference,
                    results=tmp_path / "results",
                    required=list(required),
                    optional=list(optional),
                )
            )
        except SystemExit as exc:
            return int(exc.code or 0)
        return 0

    return compare


def test_the_fixture_has_the_size_the_limits_were_set_for(tool: ModuleType) -> None:
    fixture, _ = tool.load_fixture()
    rows = fixture["passages"] + fixture["queries"]
    assert (len(fixture["passages"]), len(fixture["queries"])) == (60, 120)
    assert len({row["id"] for row in rows}) == len({row["text"] for row in rows}) == 180


def test_equal_vectors_pass_and_a_missing_optional_cell_is_named(write, compare, capsys) -> None:
    write("a")
    assert compare(optional=["b"]) == 0
    assert "NOT TESTED b" in capsys.readouterr().out


def test_a_missing_or_unknown_cell_fails(write, compare, tmp_path: Path) -> None:
    (tmp_path / "results").mkdir()
    assert compare() == 1
    write("a")
    write("other")
    assert compare() == 1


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
    ("change", "code"),
    [
        (_move("passages", [3], 0.0019), 0),
        (_move("passages", [3], 0.0021), 1),
        (_move("queries", range(120), 0.0012), 0),
        (_move("queries", range(120), 0.0017), 1),
    ],
    ids=["one-under", "one-over", "mean-under", "mean-over"],
)
def test_each_distance_limit_can_fail(write, compare, change, code: int) -> None:
    write("a", change=change)
    assert compare() == code


@pytest.mark.parametrize(("swapped", "within"), [(2, True), (3, False)])
def test_changed_top_results_are_counted(
    tool: ModuleType, write, swapped: int, within: bool
) -> None:
    def change(data) -> None:
        for row in range(swapped):
            data["queries"][row] = data["queries"][100]

    fixture, digest = tool.load_fixture()
    reference = tool.read_result(write("r"), digest, fixture)
    numbers = tool.drift(reference, tool.read_result(write("a", change=change), digest, fixture))
    assert numbers["same_top"] == 120 - swapped
    assert tool.within_limits({"max": 0, "mean": 0, "same_top": numbers["same_top"]}) is within


def _set(name: str, value):
    def change(data) -> None:
        data[name][5] = value

    return change


@pytest.mark.parametrize(
    "result",
    [
        {"change": _set("queries", 0.0)},
        {"change": _set("passages", np.nan)},
        {"change": lambda data: data.update(queries=data["queries"][:119])},
        {"fixture_sha256": "old"},
        {"model_sha256": {}},
        {"cell": "b"},
    ],
    ids=["zero", "nan", "short", "fixture", "model", "cell"],
)
def test_a_result_that_is_not_evidence_fails(write, compare, result) -> None:
    path = write("b", **result) if "cell" not in result else write("a", change=None)
    if "cell" in result:
        path.rename(path.with_name("b.npz"))
    assert compare(required=["b"]) == 1


def test_results_of_two_commits_fail(write, compare) -> None:
    write("a")
    write("b", commit="c2")
    assert compare(required=["a", "b"]) == 1


def test_the_wrong_environment_is_refused(tool: ModuleType) -> None:
    facts = {"system": "Linux", "machine": "x86_64", "memtomem_from": "installed"}
    facts["onnxruntime"] = tool.locked_onnxruntime()
    lane = {"expect_system": "Linux", "expect_machine": "x86_64", "expect_from": "installed"}
    tool.check_lane(facts, Namespace(**lane, expect_ort="locked"))
    for name, value in (("expect_machine", "arm64"), ("expect_ort", "1.23.0")):
        with pytest.raises(SystemExit, match="not the expected environment"):
            tool.check_lane(facts, Namespace(**{**lane, "expect_ort": None, name: value}))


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
