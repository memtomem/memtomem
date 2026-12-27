"""Tests for deterministic CI pytest sharding."""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path
from types import ModuleType

import pytest
import yaml


_ROOT = Path(__file__).resolve().parents[3]


def _load_tool() -> ModuleType:
    path = _ROOT / "tools" / "run_pytest_shard.py"
    spec = importlib.util.spec_from_file_location("run_pytest_shard", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sharder = _load_tool()


def _write_map(durations: dict[str, float]) -> Path:
    """Write a cost map to a temp file and return its path."""
    import json
    import tempfile

    path = Path(tempfile.mkdtemp()) / "durations.json"
    path.write_text(json.dumps({"durations": durations}), encoding="utf-8")
    return path


@pytest.mark.parametrize("count", [1, 2, 3, 5, 11])
def test_shards_are_disjoint_and_exhaustive(count: int) -> None:
    """Every pair, not just adjacent ones.

    ``zip(shards, shards[1:])`` compares 0-1 and 1-2 but never 0-2, so a bug
    that duplicated a file into the first and last shard read as clean. One
    count is not enough either: the partition arithmetic differs at count=1
    (everything in one shard) and at counts that do not divide the file set.
    """
    files = [Path(f"test_{index}.py") for index in range(11)]
    shards = [sharder.shard_files(files, index=index, count=count) for index in range(count)]

    assert set().union(*map(set, shards)) == set(files)
    assert sum(len(shard) for shard in shards) == len(files)
    for left, right in itertools.combinations(shards, 2):
        assert set(left).isdisjoint(right)


@pytest.mark.parametrize(("index", "count"), [(-1, 2), (2, 2), (0, 0)])
def test_invalid_shard_coordinates_fail(index: int, count: int) -> None:
    with pytest.raises(ValueError):
        sharder.shard_files([Path("test_one.py")], index=index, count=count)


def test_repository_discovery_excludes_golden_path() -> None:
    files = sharder.test_files(_ROOT)

    assert files
    assert all(path.name != "test_golden_path.py" for path in files)
    assert files == sorted(files)


def test_discovery_matches_both_pytest_patterns(tmp_path: Path) -> None:
    tests_root = tmp_path / "packages" / "memtomem" / "tests"
    tests_root.mkdir(parents=True)
    for name in ("test_prefix.py", "example_test.py", "test_golden_path.py", "conftest.py"):
        (tests_root / name).touch()

    names = {path.name for path in sharder.test_files(tmp_path)}

    # Both default pytest patterns are covered; golden-path and non-tests are not.
    assert names == {"test_prefix.py", "example_test.py"}


def test_shards_balance_by_recorded_cost() -> None:
    """The regression #2060 is about: equal file counts, unequal runtime.

    The stride split hands alternating files to each shard, so a suite whose
    cost sits in every *other* file splits evenly by count and lopsidedly by
    time — which is what the real suite did (4m50s against 6m03s). Asserted on
    the resulting loads, not on membership: membership is an implementation
    detail, the balance is the contract. The stride load is computed here too,
    so the fixture proves it is a case the old code got wrong.
    """
    files = [Path(f"tests/test_{index}.py") for index in range(4)]
    durations = {
        "tests/test_0.py": 100.0,
        "tests/test_1.py": 1.0,
        "tests/test_2.py": 100.0,
        "tests/test_3.py": 1.0,
    }
    load = lambda paths: sum(durations[path.as_posix()] for path in paths)  # noqa: E731

    stride = [load(files[index::2]) for index in range(2)]
    balanced = [
        load(sharder.shard_files(files, index=index, count=2, durations=durations))
        for index in range(2)
    ]

    # What the stride did: both heavy files in one shard.
    assert stride == [200.0, 2.0]
    assert max(balanced) - min(balanced) == 0.0


def test_an_unrecorded_file_is_charged_the_average_not_zero() -> None:
    """A new test file must not look free, or new files pile onto one shard.

    Charged zero, an unrecorded file sorts last *and* keeps its shard's load
    at whatever it was, so the next unrecorded file joins it, and the next —
    every file a PR adds lands together on the shard that happened to be
    lightest. The fixture is one recorded file against three new ones, which
    is the shape that tells the two rules apart: charged the average, the four
    split two and two; charged zero, the three newcomers travel as a block.
    """
    files = [Path("tests/test_known.py"), *(Path(f"tests/test_new{i}.py") for i in range(3))]
    durations = {"tests/test_known.py": 100.0}

    shards = [sharder.shard_files(files, index=i, count=2, durations=durations) for i in range(2)]

    assert sorted(len(shard) for shard in shards) == [2, 2]


def test_partition_is_deterministic_across_processes() -> None:
    """Two runners must agree without coordinating — including their hash seeds.

    Repeating the call in one interpreter proves nothing about set or dict
    iteration order, which is fixed for a process's lifetime. Each shard runs
    in its own Windows job, so the partition has to survive a different
    ``PYTHONHASHSEED``; this runs it under two.
    """
    program = textwrap.dedent(
        f"""
        import importlib.util, json
        from pathlib import Path
        spec = importlib.util.spec_from_file_location("s", {str(_ROOT / "tools" / "run_pytest_shard.py")!r})
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        root = Path({str(_ROOT)!r})
        durations = mod.load_durations(
            Path({str(_ROOT / "tools" / sharder.DURATIONS_FILE)!r})
        )
        files = mod.test_files(root)
        out = [
            [p.as_posix() for p in mod.shard_files(
                files, index=i, count=3, durations=durations, repo_root=root
            )]
            for i in range(3)
        ]
        print(json.dumps(out))
        """
    )
    runs = [
        subprocess.run(  # noqa: S603
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout
        for seed in ("0", "12345")
    ]

    assert runs[0] == runs[1]


def test_missing_or_corrupt_durations_never_break_the_shard(tmp_path: Path) -> None:
    """A stale cost hint degrades balance, never correctness.

    The file is regenerated by hand and will go stale between refreshes; a CI
    job that refused to run because of that would be worse than an unbalanced
    one.
    """
    absent = tmp_path / "nope.json"
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    wrong_shape = tmp_path / "wrong.json"
    wrong_shape.write_text('{"durations": [1, 2, 3]}', encoding="utf-8")

    assert sharder.load_durations(absent) == {}
    assert sharder.load_durations(corrupt) == {}
    assert sharder.load_durations(wrong_shape) == {}

    files = [Path(f"tests/test_{index}.py") for index in range(5)]
    shards = [sharder.shard_files(files, index=i, count=2, durations={}) for i in range(2)]
    assert sorted(path for shard in shards for path in shard) == files


def test_the_committed_cost_map_is_a_readable_map() -> None:
    """The committed artifact must parse — its *freshness* is not gated.

    Two different axes, and an earlier draft of this test conflated them.
    Coverage decays by ordinary work: every PR that adds or renames a test
    file leaves the map a little staler, and that is precisely what the
    average-cost fallback is for, so asserting a coverage percentage would
    turn routine work red for a cost hint. What is worth pinning is that the
    file we ship is a map at all — a deleted or truncated artifact is a defect
    in the committed tree, not the consequence of someone adding a test.

    Staleness is reported, not enforced: the count below shows up in ``-v``
    output when someone is already looking.
    """
    durations = sharder.load_durations(_ROOT / "tools" / sharder.DURATIONS_FILE)
    files = {path.relative_to(_ROOT).as_posix() for path in sharder.test_files(_ROOT)}

    assert durations, "committed cost map is missing, empty, or unreadable"

    # Warned, not asserted, and not on every run: a passing test's ``print`` is
    # swallowed under both ``-q`` and ``-v``, while a warning reaches the
    # summary. Silent while the map still describes most of the suite.
    covered = len(files & set(durations))
    if covered < 0.8 * len(files):
        warnings.warn(
            f"pytest shard cost map covers only {covered}/{len(files)} test files; "
            "shards will be balanced on stale data (see the note in the JSON)",
            stacklevel=1,
        )


def test_junit_report_is_summed_per_file(tmp_path: Path) -> None:
    """Per-test rows fold into per-file totals, class rows included.

    pytest emits the test class in ``classname`` and no file attribute, so the
    walk-back is the only thing connecting a row to a file. A row that cannot
    be resolved is dropped rather than guessed.
    """
    tests_root = tmp_path / "packages" / "memtomem" / "tests"
    tests_root.mkdir(parents=True)
    (tests_root / "test_thing.py").touch()
    report = tmp_path / "junit.xml"
    report.write_text(
        """<testsuites><testsuite>
        <testcase classname="packages.memtomem.tests.test_thing" name="a" time="1.5"/>
        <testcase classname="packages.memtomem.tests.test_thing.TestX" name="b" time="2.0"/>
        <testcase classname="packages.memtomem.tests.test_gone" name="c" time="9.0"/>
        </testsuite></testsuites>""",
        encoding="utf-8",
    )

    totals = sharder.durations_from_junit(report, tmp_path)

    assert totals == {"packages/memtomem/tests/test_thing.py": 3.5}


def test_absurd_but_valid_json_numbers_are_dropped_not_raised(tmp_path: Path) -> None:
    """The fallback covers hostile *values*, not just hostile syntax.

    ``load_durations`` already returns ``{}`` for unparseable JSON, but a
    well-formed map can still carry a number Python cannot use: ``10**400``
    raises ``OverflowError`` out of ``float()``, and ``1e999`` parses to
    ``inf``, which would then poison the mean every unrecorded file is charged
    and pile the whole suite onto one shard. Both are dropped per entry, so
    the healthy neighbours in the same file survive.
    """
    hostile = tmp_path / "hostile.json"
    hostile.write_text(
        '{"durations": {"a.py": %s, "b.py": 1e999, "c.py": -5, "d.py": "x", "ok.py": 2.5}}'
        % ("9" * 400),
        encoding="utf-8",
    )

    assert sharder.load_durations(hostile) == {"ok.py": 2.5}


def test_junit_cost_never_lands_on_a_namesake_file(tmp_path: Path) -> None:
    """A test class must not charge its module's cost to a same-named file.

    ``classname`` is ``<module dotted>.<class>``, so the walk-back's first
    candidate for ``test_api.py::TestRoutes`` is ``test_api/TestRoutes.py``.
    Accepting any path that happens to exist hands the module's whole cost to
    that namesake — the sharder then believes ``test_api.py`` is free and the
    balance it computes is fiction. Only files the sharder actually
    distributes are eligible.
    """
    tests_root = tmp_path / "packages" / "memtomem" / "tests"
    (tests_root / "test_api").mkdir(parents=True)
    (tests_root / "test_api.py").touch()
    (tests_root / "test_api" / "TestRoutes.py").touch()
    report = tmp_path / "junit.xml"
    report.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="packages.memtomem.tests.test_api.TestRoutes" name="a" time="7.0"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )

    totals = sharder.durations_from_junit(report, tmp_path)

    assert totals == {"packages/memtomem/tests/test_api.py": 7.0}


def test_merely_huge_finite_costs_cannot_overflow_the_shard_loads() -> None:
    """Rejecting ``inf`` per entry is not enough — the sum overflows too.

    Two entries of ``1e308`` are each finite and each pass an ``isfinite``
    check, but ``1e308 + 1e308`` is ``inf``. A shard whose load is ``inf``
    never looks like the lightest one again, so every remaining file lands
    somewhere else and the partition collapses to one loaded shard. The cap on
    a single file's claim is what makes the aggregate safe.
    """
    hostile = _write_map(
        {"a.py": 1e308, "b.py": 1e308, "c.py": 3.0, "d.py": 3.0, "e.py": 3.0, "f.py": 3.0}
    )
    durations = sharder.load_durations(hostile)
    files = [Path(name) for name in ("a.py", "b.py", "c.py", "d.py", "e.py", "f.py")]

    shards = [sharder.shard_files(files, index=i, count=2, durations=durations) for i in range(2)]

    assert sorted(len(shard) for shard in shards) == [3, 3]


def _junit(path: Path, rows: list[tuple[str, float]]) -> Path:
    """Write a minimal pytest-style JUnit report with one testcase per row."""
    cases = "".join(
        f'<testcase classname="{classname}" name="t{i}" time="{seconds}"/>'
        for i, (classname, seconds) in enumerate(rows)
    )
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
    return path


def _fake_suite(tmp_path: Path, *names: str) -> None:
    tests_root = tmp_path / "packages" / "memtomem" / "tests"
    tests_root.mkdir(parents=True)
    for name in names:
        (tests_root / f"{name}.py").touch()


def test_one_report_per_shard_merges_into_one_map(tmp_path: Path) -> None:
    """Each Windows shard writes its own report; the map needs all of them.

    The map is rewritten whole, so recording the shards one after the other
    would keep only the last shard's files. Merging is what makes the shard
    artifacts usable as the regeneration input.
    """
    _fake_suite(tmp_path, "test_a", "test_b")
    first = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_a", 1.25)])
    second = _junit(tmp_path / "s1.xml", [("packages.memtomem.tests.test_b.TestB", 4.0)])

    merged = sharder.durations_from_reports([first, second], tmp_path)

    assert merged == {
        "packages/memtomem/tests/test_a.py": 1.25,
        "packages/memtomem/tests/test_b.py": 4.0,
    }


def test_a_file_in_two_reports_is_refused_not_doubled(tmp_path: Path) -> None:
    """Shards are disjoint, so a repeated file means the wrong pair of reports.

    Two attempts of the same shard, or one report passed twice, would add a
    file's cost to itself. Refusing keeps the map from overstating it.
    """
    _fake_suite(tmp_path, "test_a", "test_b")
    first = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_a", 1.0)])
    again = _junit(
        tmp_path / "s0-retry.xml",
        [("packages.memtomem.tests.test_b", 2.0), ("packages.memtomem.tests.test_a", 1.0)],
    )

    with pytest.raises(ValueError, match="repeats 1 file"):
        sharder.durations_from_reports([first, again], tmp_path)


def test_a_report_resolving_no_file_is_refused(tmp_path: Path) -> None:
    """A report that maps to no distributed file is almost always the wrong file."""
    _fake_suite(tmp_path, "test_a")
    good = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_a", 1.0)])
    stray = _junit(tmp_path / "other.xml", [("somewhere.else.test_x", 3.0)])

    with pytest.raises(ValueError, match="no test files resolved from"):
        sharder.durations_from_reports([good, stray], tmp_path)


def test_record_cli_writes_every_report_and_the_given_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI takes the shard reports together and labels the map's platform.

    Recording happens on a developer machine from reports downloaded from a
    Windows run, so the map's ``platform`` has to come from the flag rather
    than from ``sys.platform``. The output path is redirected so the committed
    map is never touched.
    """
    out = tmp_path / "map.json"
    monkeypatch.setattr(sharder, "DURATIONS_FILE", str(out))
    first = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_pytest_shard", 2.0)])
    second = _junit(tmp_path / "s1.xml", [("packages.memtomem.tests.test_dirty", 3.0)])

    rc = sharder.main(["--record-durations", str(first), str(second), "--platform", "win32"])

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert rc == 0
    assert payload["platform"] == "win32"
    assert payload["durations"] == {
        "packages/memtomem/tests/test_dirty.py": 3.0,
        "packages/memtomem/tests/test_pytest_shard.py": 2.0,
    }


def test_record_cli_rejects_overlapping_reports_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "map.json"
    monkeypatch.setattr(sharder, "DURATIONS_FILE", str(out))
    report = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_pytest_shard", 2.0)])

    with pytest.raises(SystemExit) as excinfo:
        sharder.main(["--record-durations", str(report), str(report)])

    assert excinfo.value.code == 2
    assert not out.exists()


def test_runs_are_averaged_per_file(tmp_path: Path) -> None:
    """A noisy file must not carry one run's spike into every later partition.

    Measured on Windows CI: one file took 28 s in one run and 82 s in the next.
    A file each run recorded gets the mean; a file only one run recorded keeps
    that run's value rather than being diluted by runs that never saw it.
    """
    _fake_suite(tmp_path, "test_a", "test_b", "test_c")
    run1 = [
        _junit(tmp_path / "r1s0.xml", [("packages.memtomem.tests.test_a", 28.0)]),
        _junit(tmp_path / "r1s1.xml", [("packages.memtomem.tests.test_b", 4.0)]),
    ]
    run2 = [
        _junit(tmp_path / "r2s0.xml", [("packages.memtomem.tests.test_a", 82.0)]),
        _junit(tmp_path / "r2s1.xml", [("packages.memtomem.tests.test_c", 6.0)]),
    ]

    averaged = sharder.durations_from_runs([run1, run2], tmp_path)

    assert averaged == {
        "packages/memtomem/tests/test_a.py": 55.0,
        "packages/memtomem/tests/test_b.py": 4.0,
        "packages/memtomem/tests/test_c.py": 6.0,
    }


def test_overlap_inside_one_run_is_still_refused(tmp_path: Path) -> None:
    """Averaging across runs must not relax the per-run disjointness check."""
    _fake_suite(tmp_path, "test_a")
    report = _junit(tmp_path / "s0.xml", [("packages.memtomem.tests.test_a", 1.0)])

    with pytest.raises(ValueError, match="repeats 1 file"):
        sharder.durations_from_runs([[report, report]], tmp_path)


def test_record_cli_averages_one_flag_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each ``--record-durations`` is one run; repeating the flag averages the runs."""
    out = tmp_path / "map.json"
    monkeypatch.setattr(sharder, "DURATIONS_FILE", str(out))
    first = _junit(tmp_path / "r1.xml", [("packages.memtomem.tests.test_pytest_shard", 2.0)])
    second = _junit(tmp_path / "r2.xml", [("packages.memtomem.tests.test_pytest_shard", 6.0)])

    rc = sharder.main(["--record-durations", str(first), "--record-durations", str(second)])

    assert rc == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["durations"] == {"packages/memtomem/tests/test_pytest_shard.py": 4.0}


def _ci_jobs() -> dict[str, dict]:
    workflow = (_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    return yaml.safe_load(workflow)["jobs"]


def _shard_jobs() -> dict[str, tuple[list[int], int]]:
    """Map each CI job that runs the sharder to its matrix list and ``--shard-count``."""
    found: dict[str, tuple[list[int], int]] = {}
    for job_id, job in _ci_jobs().items():
        commands = [step.get("run", "") for step in job.get("steps", [])]
        sharded = [command for command in commands if "tools/run_pytest_shard.py" in command]
        if not sharded:
            continue
        assert len(sharded) == 1, f"{job_id} runs the sharder more than once"
        count = re.search(r"--shard-count (\d+)", sharded[0])
        assert count, f"{job_id} runs the sharder without --shard-count"
        # A literal index would run one partition on every leg of the matrix.
        assert "--shard-index ${{ matrix.shard }}" in sharded[0], job_id
        found[job_id] = (job["strategy"]["matrix"]["shard"], int(count.group(1)))
    return found


def test_every_ci_shard_list_matches_its_shard_count() -> None:
    """A matrix list that disagrees with ``--shard-count`` runs part of the suite.

    With ``shard: [0, 1]`` and ``--shard-count 3``, shard 2's files run nowhere
    and every check stays green. The job set is pinned too, so a job that stops
    calling the sharder cannot make this pass by having nothing to compare.
    """
    jobs = _shard_jobs()

    assert set(jobs) == {"test-ubuntu-shard", "test-macos-shard", "test-windows-shard"}
    for job_id, (shards, count) in jobs.items():
        assert shards == list(range(count)), (job_id, shards, count)


def test_each_required_test_check_gates_only_its_own_os() -> None:
    """``test (<os>)`` are required checks; each must wait on that OS's shards alone.

    ``needs.<job>.result`` is one result for a whole matrix, so an aggregator
    that needed a combined os x shard job would turn red for another OS's
    failure, and one that needed nothing would pass before any test ran. A
    step condition or ``continue-on-error`` would let the gate step be skipped
    or its failure ignored while the check still reports success.
    """
    expected = {
        "test (ubuntu-latest)": "test-ubuntu-shard",
        "test (macos-latest)": "test-macos-shard",
        "test (windows-latest)": "test-windows-shard",
    }
    by_name = {job.get("name"): job for job in _ci_jobs().values()}

    for check, shard_job in expected.items():
        job = by_name[check]
        assert job["needs"] == [shard_job], (check, job["needs"])
        assert job["if"] == "${{ always() }}", check
        assert "continue-on-error" not in job, check
        [gate] = job["steps"]
        assert set(gate) == {"name", "env", "run"}, (check, sorted(gate))
        result = gate["env"]["SHARD_RESULT"]
        assert result == f"${{{{ needs.{shard_job}.result }}}}", (check, result)
        # rstrip: a ``run: |`` block of the same command ends in a newline.
        assert gate["run"].rstrip("\n") == 'test "$SHARD_RESULT" = success', check


def test_security_gates_runs_after_any_dependency_result() -> None:
    """``security-gates`` is a required check standing in for five jobs that are not.

    Without ``always()`` it is skipped when a dependency fails, and a skipped
    required check counts as passing. ``!cancelled()`` is not enough either:
    cancelling a PR's current run would skip it the same way (#3569).
    """
    [job] = [job for job in _ci_jobs().values() if job.get("name") == "security-gates"]
    needs = ["test-js", "test-opencode-plugin", "vendored-assets", "python-deps", "bandit"]

    assert job["needs"] == needs, job["needs"]
    assert job["if"] == "${{ always() }}"
    assert "continue-on-error" not in job
    [gate] = job["steps"]
    assert set(gate) == {"name", "env", "run"}, sorted(gate)
    expected = {f"${{{{ needs.{need}.result }}}}" for need in needs}
    assert set(gate["env"].values()) == expected, gate["env"]
    # The whole script, so a loop that skips a result or a branch that exits 0
    # cannot pass.
    results = " ".join(f'"${name}"' for name in gate["env"])
    assert gate["run"] == (
        "set -euo pipefail\n"
        f"for result in {results}; do\n"
        '  if [ "$result" != "success" ]; then\n'
        '    echo "security dependency did not succeed: $result" >&2\n'
        "    exit 1\n"
        "  fi\n"
        "done\n"
    ), gate["run"]


_AGGREGATORS = {"test-ubuntu", "test-macos", "test-windows", "security-gates"}


def test_ci_groups_each_job_per_pull_request_and_no_other_events() -> None:
    """Each non-aggregator job has its own group per PR; other events never share one.

    A workflow-level group held a PR's newer run with no jobs until the older
    run completed, and a cancelled run waits for its ``always()`` aggregators
    to get runners (#3569), so the groups are per job. The aggregators have
    none: they are the required checks and must run in every run. The job id
    is literal in each key because ``github.job`` is not set when the group is
    evaluated, so a copied block would merge two jobs' groups. A group shared by
    every ``main`` push would drop a pending job when a newer one queues, even
    without ``cancel-in-progress``, so other events key on ``github.run_id``;
    ``github.ref`` is ``refs/pull/<n>/merge`` for each ``pull_request``
    activity this workflow takes.
    """
    workflow = yaml.safe_load((_ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))
    key = "${{ github.event_name == 'pull_request' && github.ref || github.run_id }}"

    assert "concurrency" not in workflow
    # YAML 1.1 reads the ``on:`` key as the boolean True.
    events = workflow[True]
    assert set(events) == {"push", "pull_request", "merge_group", "workflow_dispatch"}
    # Only the default PR activities have been checked against the ref key.
    assert events["pull_request"] == {"branches": ["main"]}
    assert events["merge_group"] == {"branches": ["main"], "types": ["checks_requested"]}
    # Release preflight looks for a separate push run on the final main SHA.
    assert events["push"] == {"branches": ["main"]}
    # ``always()`` with or without ``${{ }}`` counts. So does one inside a larger
    # condition, which may not run unconditionally; this fails, it never misses.
    always = {
        job_id for job_id, job in workflow["jobs"].items() if "always()" in str(job.get("if", ""))
    }
    assert always == _AGGREGATORS, always
    for job_id, job in workflow["jobs"].items():
        if job_id in _AGGREGATORS:
            assert "concurrency" not in job, job_id
            continue
        matrix = job.get("strategy", {}).get("matrix")
        if matrix is not None:
            # A second axis would give legs that share a shard one group.
            assert set(matrix) == {"shard"}, (job_id, matrix)
        shard = "${{ matrix.shard }}-" if matrix is not None else ""
        assert job.get("concurrency") == {
            "group": f"ci-{job_id}-{shard}{key}",
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
        }, job_id
