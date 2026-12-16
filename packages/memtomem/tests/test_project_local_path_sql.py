"""``project_local_path_sql`` agrees with ``classify_scope`` case by case (#3719).

``GET /api/stats`` applies the Sources tree's ``project_local`` tier rule in the
SQL statement that counts, so the fragment has to call each stored key what
``classify_scope`` calls it. Each case is run through both: the fragment over
the path bound as a value, and ``classify_scope(..., resolved=True)``, which
compares the key as given the way the SQL does. The cases where the two are
known to differ (a key that now resolves elsewhere, Windows case folding,
macOS Unicode folding) are left out here and stated in the fragment's comment.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

from memtomem.config import classify_scope
from memtomem.storage.sqlite_visibility import project_local_path_sql


def _sql_says_local(path: str, roots: frozenset[Path]) -> bool:
    fragment, params = project_local_path_sql("x.p", roots)
    db = sqlite3.connect(":memory:")
    try:
        row = db.execute(
            f"SELECT {fragment} FROM (SELECT ? AS p) x",  # nosec B608
            [*params, path],
        ).fetchone()
    finally:
        db.close()
    return bool(row[0])


def _python_says_local(path: str, roots: frozenset[Path]) -> bool:
    return classify_scope(path, resolved_roots=roots, resolved=True)[0] == "project_local"


@pytest.fixture
def base(tmp_path) -> Path:
    return tmp_path.resolve()


def _cases(base: Path) -> list[tuple[str, str, frozenset[Path], bool]]:
    local = base / "p" / ".memtomem" / "memories.local"
    shared = base / "p" / ".memtomem" / "memories"
    nested_shared = local / "child" / ".memtomem" / "memories"
    nested_local = shared / "child" / ".memtomem" / "memories.local"
    roots = frozenset({local, shared})
    nested_roots = frozenset({local, nested_shared, shared, nested_local})
    repo = frozenset({base / "repo"})
    sep = os.sep
    return [
        ("the registered root itself", str(local), roots, True),
        ("a file under the root", str(local / "a.md"), roots, True),
        ("a nested file", str(local / "sub" / "b.md"), roots, True),
        (
            "a nested second marker",
            str(local / "x" / ".memtomem" / "memories.local" / "y.md"),
            roots,
            True,
        ),
        (
            "a registered shared tier nested inside a local tier",
            str(nested_shared / "s.md"),
            nested_roots,
            False,
        ),
        (
            "an unregistered shared path inside a registered local tier",
            str(nested_shared / "s.md"),
            roots,
            True,
        ),
        (
            "a registered local tier nested inside a shared tier",
            str(nested_local / "l.md"),
            nested_roots,
            True,
        ),
        (
            "an unregistered local path inside a registered shared tier",
            str(nested_local / "l.md"),
            roots,
            False,
        ),
        (
            "a sibling of the root",
            str(base / "p" / ".memtomem" / "memories.local2" / "x.md"),
            roots,
            False,
        ),
        (
            "a sibling prefix that holds a valid marker further on",
            f"{local}2{sep}.memtomem{sep}memories.local{sep}y.md",
            roots,
            False,
        ),
        (
            "an unregistered local dir",
            str(base / "o" / ".memtomem" / "memories.local" / "b.md"),
            roots,
            False,
        ),
        ("a project_shared file", str(shared / "c.md"), roots, False),
        ("a user file", str(base / "notes" / "n.md"), roots, False),
        ("a trailing slash", f"{local}{sep}a.md{sep}", roots, True),
        (
            "the marker at the very end",
            str(base / "repo" / ".memtomem" / "memories.local"),
            repo,
            True,
        ),
        (
            "the marker before a final newline",
            str(base / "repo" / ".memtomem" / "memories.local") + "\n",
            repo,
            True,
        ),
        (
            "a newline that is not final",
            str(base / "repo" / ".memtomem" / "memories.local") + "\nx",
            repo,
            False,
        ),
        ("no root registered", str(local / "a.md"), frozenset(), False),
    ]


def test_each_case_is_classified_as_classify_scope_classifies_it(base):
    for label, path, roots, expected in _cases(base):
        python = _python_says_local(path, roots)
        assert python is expected, f"case {label!r}: the expectation is wrong"
        assert _sql_says_local(path, roots) is python, f"case {label!r}"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX anchor and separator spelling")
def test_the_marker_at_index_zero_is_not_project_local():
    roots = frozenset({Path("/")})
    for path in ("/.memtomem/memories.local", "/.memtomem/memories.local/x.md"):
        assert _python_says_local(path, roots) is False
        assert _sql_says_local(path, roots) is False
    # Under the anchor root, a marker past index 0 still is.
    assert _python_says_local("/a/.memtomem/memories.local/x.md", roots) is True
    assert _sql_says_local("/a/.memtomem/memories.local/x.md", roots) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX separator spelling")
def test_backslashes_find_the_marker_but_not_a_posix_root(base):
    """``\\`` is not a separator on POSIX: the key matches the marker after
    ``classify_scope``'s ``\\`` → ``/`` step, but is not under the root."""
    local = base / "p" / ".memtomem" / "memories.local"
    path = str(local) + "\\a.md"
    roots = frozenset({local})
    assert _python_says_local(path, roots) is False
    assert _sql_says_local(path, roots) is False
    windows_spelled = "C:\\p\\.memtomem\\memories.local\\a.md"
    assert _python_says_local(windows_spelled, roots) is False
    assert _sql_says_local(windows_spelled, roots) is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX separator spelling")
def test_a_backslash_spelled_marker_under_a_registered_ancestor_is_local(base):
    """The ``\\`` → ``/`` step is what finds the marker here; dropping it fails this."""
    repo = base / "repo"
    path = f"{repo}/a\\.memtomem\\memories.local\\x.md"
    roots = frozenset({repo})
    assert _python_says_local(path, roots) is True
    assert _sql_says_local(path, roots) is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX separator spelling")
def test_a_noncanonical_key_is_a_known_difference(base):
    """Parity assumes canonical stored keys, which ``norm_path`` writes.

    The Home list classifies the ``Path`` storage hands back, which collapses
    ``//``; the SQL reads the stored text, which then holds no marker.
    """
    local = base / "p" / ".memtomem" / "memories.local"
    path = f"{base}/p/.memtomem//memories.local/a.md"
    roots = frozenset({local})
    assert _python_says_local(str(Path(path)), roots) is True
    assert _sql_says_local(path, roots) is False


def test_the_roots_are_unicode_folded_like_stored_keys(base, monkeypatch):
    """With folding in force (macOS), an NFC key matches a root spelled NFD.

    ``classify_scope`` compares the ``Path``\\s unfolded, so it says no: one of
    the documented differences. Folding is forced here so the case runs on
    every platform.
    """
    import unicodedata

    from memtomem.storage import sqlite_visibility

    monkeypatch.setattr(
        sqlite_visibility, "fold_path_form", lambda p: unicodedata.normalize("NFC", p)
    )
    nfd_root = base / unicodedata.normalize("NFD", "café") / ".memtomem" / "memories.local"
    nfc_key = str(
        base / unicodedata.normalize("NFC", "café") / ".memtomem" / "memories.local" / "a.md"
    )
    roots = frozenset({nfd_root})

    assert _sql_says_local(nfc_key, roots) is True
    assert _python_says_local(nfc_key, roots) is False


def test_two_thousand_roots_bind_as_one_parameter(base):
    roots = frozenset(base / f"p{i}" / ".memtomem" / "memories.local" for i in range(2000))
    fragment, params = project_local_path_sql("x.p", roots)

    assert len(params) == 2
    assert fragment.count("?") == 2
    inside = base / "p1999" / ".memtomem" / "memories.local" / "a.md"
    assert _sql_says_local(str(inside), roots) is True
    assert (
        _sql_says_local(str(base / "q" / ".memtomem" / "memories.local" / "a.md"), roots) is False
    )
