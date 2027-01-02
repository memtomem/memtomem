"""Delete a test's ``tmp_path`` once its teardown has been reported without a failure.

A full run leaves about 12 GB of ``tmp_path`` directories, and with ``--basetemp``
they stay until a later run is given the same path. pytest's own
``tmp_path_retention_policy = "failed"`` is not usable here: it deletes inside the
``tmp_path`` finalizer, which runs before an autouse ``monkeypatch`` is undone, so a
test that replaces ``os.open`` or ``os.stat`` breaks the deletion and errors at
teardown.

A test that failed in any phase keeps its directory. Skipped and expected-failure
tests do not. The deletion is best effort: a file that cannot be removed stays.
"""

from __future__ import annotations

import shutil

import pytest

_FAILED = pytest.StashKey[bool]()


def _made_by_pytest(item: pytest.Item) -> bool:
    """Whether ``tmp_path`` and its factory are pytest's own.

    An override of either may return a directory that other tests share.
    """
    info = getattr(item, "_fixtureinfo", None)
    defs = info.name2fixturedefs if info else {}
    return all(
        name in defs and defs[name][-1].func.__module__ == "_pytest.tmpdir"
        for name in ("tmp_path", "tmp_path_factory")
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]):
    """Decide on the teardown report, which also covers a teardown hook that raised."""
    report = yield
    if report.failed:
        item.stash[_FAILED] = True
    elif report.when == "teardown" and not item.stash.get(_FAILED, False):
        path = (getattr(item, "funcargs", None) or {}).get("tmp_path")
        if path is not None and _made_by_pytest(item):
            shutil.rmtree(path, ignore_errors=True)
    return report
