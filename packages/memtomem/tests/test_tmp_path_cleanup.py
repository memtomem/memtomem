"""``_tmp_path_cleanup``: only a test that failed in some phase keeps its ``tmp_path``."""

from __future__ import annotations

from pathlib import Path

import _tmp_path_cleanup
import pytest

pytest_plugins = ["pytester"]

_CONFTEST = f"""
import sys
sys.path.insert(0, {str(Path(__file__).parent)!r})
from _tmp_path_cleanup import pytest_runtest_makereport
import pytest

class Late:
    # Outermost, so it raises after every other teardown hook has finished.
    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_runtest_teardown(self, item):
        result = yield
        if item.name == "test_late_teardown_error":
            raise RuntimeError("late")
        return result

def pytest_configure(config):
    config.pluginmanager.register(Late())

@pytest.fixture(autouse=True)
def _patched_first(monkeypatch):
    pass

@pytest.fixture
def breaks_at_teardown(tmp_path):
    yield
    raise RuntimeError("teardown")

@pytest.fixture
def breaks_at_setup(tmp_path):
    raise RuntimeError("setup")

@pytest.fixture
def through_a_fixture(tmp_path):
    (tmp_path / "f").write_text("x")
"""

_CASES = """
import os
import pytest

def test_passes(tmp_path):
    (tmp_path / "f").write_text("x")

def test_uses_a_fixture(through_a_fixture):
    pass

def test_patches_os(tmp_path, monkeypatch):
    (tmp_path / "d").mkdir()
    def refuse(*args, **kwargs):
        raise AssertionError("patched os reached by the cleanup")
    for name in ("open", "stat", "lstat", "scandir", "unlink", "rmdir"):
        monkeypatch.setattr(os, name, refuse)

def test_fails(tmp_path):
    assert False

def test_setup_error(tmp_path, breaks_at_setup):
    pass

def test_teardown_error(breaks_at_teardown):
    pass

def test_late_teardown_error(tmp_path):
    pass

def test_skips(tmp_path):
    pytest.skip("later")

@pytest.mark.xfail
def test_expected_failure(tmp_path):
    assert False

@pytest.mark.xfail(strict=True)
def test_unexpected_pass(tmp_path):
    pass
"""


def test_only_failed_tests_keep_their_directory(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(_CASES)
    base = pytester.path / "base"

    result = pytester.runpytest_subprocess("--basetemp", str(base))

    result.assert_outcomes(passed=5, failed=2, errors=3, skipped=1, xfailed=1)
    kept = {p.name for p in base.iterdir() if p.is_dir() and not p.is_symlink()}
    assert kept == {
        "test_fails0",
        "test_setup_error0",
        "test_teardown_error0",
        "test_late_teardown_error0",
        "test_unexpected_pass0",
    }


def test_an_overridden_tmp_path_is_left_alone(pytester: pytest.Pytester) -> None:
    """The shared directory sits beside pytest's own, so its location proves nothing."""
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile("""
import pytest

@pytest.fixture(scope="session")
def shared(tmp_path_factory):
    return tmp_path_factory.mktemp("shared")

@pytest.fixture
def tmp_path(shared):
    return shared

def test_first(tmp_path):
    assert tmp_path.is_dir()

def test_second(tmp_path):
    assert tmp_path.is_dir()
""")

    pytester.runpytest_subprocess().assert_outcomes(passed=2)


def test_a_shared_directory_from_an_overridden_factory_is_left_alone(
    pytester: pytest.Pytester,
) -> None:
    """pytest's own ``tmp_path`` is in use here, but what it returns is shared."""
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile("""
import pytest

class Shared:
    def __init__(self, real):
        self._retention_policy = real._retention_policy
        self._path = real.mktemp("shared")

    def mktemp(self, basename, numbered=True):
        return self._path

@pytest.fixture(scope="session")
def tmp_path_factory(tmp_path_factory):
    return Shared(tmp_path_factory)

def test_first(tmp_path):
    assert tmp_path.is_dir()

def test_second(tmp_path):
    assert tmp_path.is_dir()
""")

    pytester.runpytest_subprocess().assert_outcomes(passed=2)


def test_this_suite_runs_the_hook(pytestconfig: pytest.Config) -> None:
    impls = pytestconfig.hook.pytest_runtest_makereport.get_hookimpls()

    assert _tmp_path_cleanup.pytest_runtest_makereport in [impl.function for impl in impls]
