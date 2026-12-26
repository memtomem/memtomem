"""The ``install`` admission field: what was installed, not where (#4393)."""

from __future__ import annotations

import importlib.metadata
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from memtomem import _admission

_ROWS = {
    "memtomem/__init__.py": "sha256=aaa",
    "memtomem/server.py": "sha256=bbb",
}


def _dist(site: Path, name: str, version: str | None, record: str | None = None) -> Path:
    info = site / f"{name.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    lines = ["Metadata-Version: 2.1", f"Name: {name}"]
    if version is not None:
        lines.append(f"Version: {version}")
    (info / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if record is not None:
        (info / "RECORD").write_bytes(record.encode("utf-8"))
    return info


def _record(rows: dict[str, str], *extra: str, newline: str = "\n") -> str:
    lines = [f"{path},{digest},1" for path, digest in rows.items()]
    return newline.join([*lines, *extra, "memtomem-1.0.dist-info/RECORD,,"]) + newline


def _site(
    root: Path, *, record: str | None = None, others: dict[str, str] | None = None
) -> tuple[Path, Path]:
    """A site directory with an index install of memtomem; and its dist-info."""
    package = root / "memtomem"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    info = _dist(root, "memtomem", "1.0", record if record is not None else _record(_ROWS))
    for name, version in (others or {"mcp": "2.4.0"}).items():
        _dist(root, name, version)
    return root, info


def _field(site: Path, package_dir: Path | None = None) -> list[str] | None:
    inventory = _admission.take_inventory(importlib.metadata.distributions(path=[str(site)]))
    return _admission.index_install(
        inventory, package_dir=package_dir or site / "memtomem", version="1.0"
    )


@pytest.fixture(autouse=True)
def _no_pythonpath(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTHONPATH", raising=False)


# ── what is equal ────────────────────────────────────────────────────────────


def test_environments_that_differ_only_in_dependency_versions_match(tmp_path: Path) -> None:
    """The uvx case: another path and another ``mcp``, the same memtomem."""
    old, _ = _site(tmp_path / "old", others={"mcp": "2.4.0", "mcp-types": "2.4.0"})
    new, _ = _site(tmp_path / "new", others={"mcp": "2.4.1", "mcp-types": "2.4.1"})

    field = _field(old)

    assert field is not None and field[0] == "index"
    assert field == _field(new)


def test_the_installer_does_not_change_the_field(tmp_path: Path) -> None:
    """Console scripts hash the environment's path; pip writes CRLF and bytecode rows."""
    uv, _ = _site(
        tmp_path / "uv",
        record=_record(_ROWS, "../../../bin/mm,sha256=one,1"),
    )
    pip, _ = _site(
        tmp_path / "pip",
        record=_record(
            dict(reversed(_ROWS.items())),
            "../../../bin/mm,sha256=two,1",
            "memtomem/__pycache__/server.cpython-312.pyc,,",
            "memtomem/legacy.pyc,,",
            newline="\r\n",
        ),
    )

    assert _field(uv) is not None
    assert _field(uv) == _field(pip)


def test_names_are_normalized_and_their_order_does_not_matter(tmp_path: Path) -> None:
    one, _ = _site(tmp_path / "one", others={"Foo_Bar": "1", "zed": "1"})
    two, _ = _site(tmp_path / "two", others={"foo-bar": "1", "zed": "1"})
    found = list(importlib.metadata.distributions(path=[str(one)]))

    forward, backward = (_admission.take_inventory(f) for f in (found, reversed(found)))

    assert _field(one) == _field(two)
    assert forward is not None and backward is not None
    assert (forward.names, forward.versions) == (backward.names, backward.versions)


# ── what differs ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "others",
    [
        {"mcp": "2.4.0", "sentence-transformers": "5.0"},
        {"onnxruntime": "1.0"},
    ],
    ids=["added", "replaced"],
)
def test_another_set_of_packages_differs(tmp_path: Path, others: dict[str, str]) -> None:
    base, _ = _site(tmp_path / "base")
    other, _ = _site(tmp_path / "other", others=others)

    assert _field(base) is not None and _field(other) is not None
    assert _field(base) != _field(other)


def test_another_package_file_differs(tmp_path: Path) -> None:
    base, _ = _site(tmp_path / "base")
    other, _ = _site(
        tmp_path / "other", record=_record({**_ROWS, "memtomem/server.py": "sha256=ccc"})
    )

    assert _field(other) is not None
    assert _field(base) != _field(other)


def test_another_version_interpreter_or_machine_differs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _site(tmp_path / "site")
    inventory = _admission.take_inventory(importlib.metadata.distributions(path=[str(site)]))
    base = _field(site)
    newer = _admission.index_install(inventory, package_dir=site / "memtomem", version="1.1")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "base_prefix", str(tmp_path / "another-python"))
        interpreter = _field(site)
    with monkeypatch.context() as patch:
        patch.setattr(sys, "implementation", SimpleNamespace(name="another-python"))
        implementation = _field(site)
    with monkeypatch.context() as patch:
        # An in-place upgrade changes the patch version only.
        patch.setattr(_admission.platform, "python_version", lambda: "3.12.999")
        python = _field(site)
    with monkeypatch.context() as patch:
        patch.setattr(_admission.platform, "machine", lambda: "another-machine")
        machine = _field(site)

    assert None not in (base, newer, interpreter, implementation, python, machine)
    assert base not in (newer, interpreter, implementation, python, machine)


def test_an_unknown_machine_is_not_an_index_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, _ = _site(tmp_path / "site")
    monkeypatch.setattr(_admission.platform, "machine", lambda: "")

    assert _field(site) is None


# ── what is not confirmed ────────────────────────────────────────────────────


def _no_record(site: Path, info: Path) -> None:
    (info / "RECORD").unlink()


def _direct_url_file(site: Path, info: Path) -> None:
    (info / "direct_url.json").write_text("", encoding="utf-8")


def _direct_url_row(site: Path, info: Path) -> None:
    row = "memtomem-1.0.dist-info/direct_url.json,sha256=x,1"
    (info / "RECORD").write_text(_record(_ROWS, row), encoding="utf-8")


def _row_without_a_hash(site: Path, info: Path) -> None:
    (info / "RECORD").write_text(_record({**_ROWS, "memtomem/x.py": ""}), encoding="utf-8")


def _an_unterminated_quote(site: Path, info: Path) -> None:
    text = 'memtomem/__init__.py,sha256=aaa,1\n"bin/mm,sha256=x,1\nmemtomem/server.py,sha256=b,1\n'
    (info / "RECORD").write_text(text, encoding="utf-8")


def _no_initializer_row(site: Path, info: Path) -> None:
    (info / "RECORD").write_text(_record({"memtomem/server.py": "sha256=b"}), encoding="utf-8")


def _two_distributions(site: Path, info: Path) -> None:
    _dist(site, "memtomem", "0.9", _record(_ROWS))


def _a_package_without_a_version(site: Path, info: Path) -> None:
    _dist(site, "broken", None)


def _unreadable_record(site: Path, info: Path) -> None:
    (info / "RECORD").write_bytes(b"\xff\xfe\xff")


@pytest.mark.parametrize(
    "spoil",
    [
        _no_record,
        _direct_url_file,
        _direct_url_row,
        _row_without_a_hash,
        _an_unterminated_quote,
        _no_initializer_row,
        _two_distributions,
        _a_package_without_a_version,
        _unreadable_record,
    ],
)
def test_an_install_that_is_not_confirmed_is_not_an_index_install(
    tmp_path: Path, spoil: Callable[[Path, Path], None]
) -> None:
    site, info = _site(tmp_path / "site")
    assert _field(site) is not None

    spoil(site, info)

    assert _field(site) is None


def test_pythonpath_is_not_an_index_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It can shadow any package, an optional one included, and no metadata says so."""
    site, _ = _site(tmp_path / "site")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))

    assert _field(site) is None


def test_code_loaded_from_elsewhere_is_not_the_index_install(tmp_path: Path) -> None:
    site, _ = _site(tmp_path / "site")
    checkout = tmp_path / "checkout" / "memtomem"
    checkout.mkdir(parents=True)

    assert _field(site, package_dir=checkout) is None


def test_checkouts_that_link_one_initializer_are_compared_by_their_own_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import memtomem

    site, _ = _site(tmp_path / "site")
    checkouts = [tmp_path / name / "memtomem" for name in ("one", "two")]
    for checkout in checkouts:
        checkout.mkdir(parents=True)
        try:
            (checkout / "__init__.py").symlink_to(site / "memtomem" / "__init__.py")
        except OSError:
            pytest.skip("symlinks are not available")
    inventory = _admission.take_inventory(importlib.metadata.distributions(path=[str(site)]))
    monkeypatch.setattr(_admission, "_inventory", lambda: inventory)

    monkeypatch.setattr(memtomem, "__file__", str(site / "memtomem" / "__init__.py"))
    assert _admission.install_fields()[0] == "index"
    for checkout in checkouts:
        monkeypatch.setattr(memtomem, "__file__", str(checkout / "__init__.py"))
        assert _admission.install_fields() == [
            "path",
            sys.prefix,
            str(checkout.resolve()),
            memtomem.__version__,
        ]


def test_the_path_form_keeps_the_three_paths_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import memtomem

    monkeypatch.setattr(_admission, "_inventory", lambda: None)

    assert _admission.install_fields() == [
        "path",
        sys.prefix,
        str(Path(memtomem.__file__).parent.resolve()),
        memtomem.__version__,
    ]


def test_neither_form_equals_the_untagged_list_of_earlier_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.8.0 and earlier sent ``[prefix, package directory, version]``."""
    import memtomem

    site, _ = _site(tmp_path / "site")
    monkeypatch.setattr(memtomem, "__file__", str(site / "memtomem" / "__init__.py"))
    monkeypatch.setattr(memtomem, "__version__", "1.0")
    legacy = {"install": [sys.prefix, str((site / "memtomem").resolve()), "1.0"]}
    inventory = _admission.take_inventory(importlib.metadata.distributions(path=[str(site)]))

    for form, found in (("index", inventory), ("path", None)):
        monkeypatch.setattr(_admission, "_inventory", lambda found=found: found)
        ours = {"install": _admission.install_fields()}
        assert ours["install"][0] == form
        assert _admission.differences(ours, legacy) == ["install"]
        assert _admission.differences(legacy, ours) == ["install"]


# ── the dependency digest ────────────────────────────────────────────────────


def test_the_dependency_digest_follows_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    digests = []
    for name, version in (("a", "2.4.0"), ("b", "2.4.1"), ("c", "2.4.0")):
        site, _ = _site(tmp_path / name, others={"mcp": version})
        inventory = _admission.take_inventory(importlib.metadata.distributions(path=[str(site)]))
        monkeypatch.setattr(_admission, "_inventory", lambda inventory=inventory: inventory)
        digests.append(_admission.dependency_digest())

    assert None not in digests
    assert digests[0] == digests[2] != digests[1]


def test_an_unknown_inventory_has_no_dependency_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_admission, "_inventory", lambda: None)

    assert _admission.dependency_digest() is None


def test_a_failure_while_listing_is_an_unknown_inventory() -> None:
    def broken():
        yield from ()
        raise OSError("unreadable")

    assert _admission.take_inventory(broken()) is None


@pytest.mark.parametrize("fails", [False, True])
def test_the_packages_are_listed_once_and_a_failure_compares_the_paths(
    monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    calls = []

    def distributions():
        calls.append(1)
        if fails:
            raise OSError("unreadable")
        return iter(())

    _admission._inventory.cache_clear()
    monkeypatch.setattr(_admission.importlib.metadata, "distributions", distributions)
    try:
        assert _admission.install_fields()[0] == "path"
        assert (_admission.dependency_digest() is None) is fails
    finally:
        _admission._inventory.cache_clear()
    assert calls == [1]
