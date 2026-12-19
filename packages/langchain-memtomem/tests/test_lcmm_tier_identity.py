"""#3268: a root is judged by the registered tier whose directory holds it.

A shared tier registered inside a local one is judged by the shared tier, the
deepest registered root that holds it (#3980): it opens as ``project_shared``
with consent and is refused without it. A differently cased spelling of a
registered tier that does not exist yet cannot be told apart from it, so opening
a store there is refused. Neither refusal creates anything.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from langchain_memtomem import MemtomemPipelineStore


def _register(home: Path, *tiers: Path) -> None:
    (home / ".memtomem").mkdir(parents=True, exist_ok=True)
    (home / ".memtomem" / "config.json").write_text(
        json.dumps({"indexing": {"project_memory_dirs": [str(t) for t in tiers]}})
    )


async def test_a_root_in_a_shared_tier_nested_in_a_local_one_opens_as_shared(
    isolated_home: Path, tmp_path: Path
) -> None:
    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _register(isolated_home, local, shared)

    with pytest.raises(ValueError, match="confirm_project_shared"):
        await MemtomemPipelineStore.open(shared / "app-store", confirm_project_shared=False)
    assert not (shared / "app-store").exists()

    store = await MemtomemPipelineStore.open(shared / "app-store", confirm_project_shared=True)
    try:
        assert store.scope == "project_shared"
    finally:
        await store.aclose()


async def test_a_root_under_an_alias_of_an_absent_tier_is_refused(
    isolated_home: Path, tmp_path: Path
) -> None:
    (tmp_path / "proj").mkdir()
    _register(isolated_home, tmp_path / "proj" / ".memtomem" / "memories")
    root = tmp_path / "proj" / ".MEMTOMEM" / "MEMORIES" / "app-store"

    with pytest.raises(Exception) as exc_info:
        await MemtomemPipelineStore.open(root)

    assert type(exc_info.value).__name__ == "TargetTierUnknown"
    assert not (tmp_path / "proj" / ".MEMTOMEM").exists()
    assert not (tmp_path / "proj" / ".memtomem").exists()


async def test_a_root_in_a_plain_shared_tier_still_opens_with_consent(
    isolated_home: Path, tmp_path: Path
) -> None:
    """Positive control for the refusals above."""
    tier = tmp_path / "proj" / ".memtomem" / "memories"
    tier.mkdir(parents=True)
    _register(isolated_home, tier)

    store = await MemtomemPipelineStore.open(tier / "app-store", confirm_project_shared=True)
    try:
        assert store.scope == "project_shared"
        await store.aput(("users",), "k", {"text": "apples"})
        assert [i.key for i in await store.asearch(("users",), query="apples")] == ["k"]
    finally:
        await store.aclose()


# #3983: the store's own normalisation of ``root`` --------------------------

UNKNOWN_USER_ROOT = "~no_such_user_3983/app-store"
POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="ntpath.expanduser guesses ~user as a sibling of the current profile",
)


@POSIX_ONLY
async def test_an_unexpandable_root_is_refused_without_naming_it() -> None:
    with pytest.raises(Exception) as constructed:
        MemtomemPipelineStore(UNKNOWN_USER_ROOT)
    with pytest.raises(Exception) as opened:
        await MemtomemPipelineStore.open(UNKNOWN_USER_ROOT)

    for exc_info in (constructed, opened):
        assert type(exc_info.value).__name__ == "TargetTierUnknown"
        assert "no_such_user" not in str(exc_info.value)


def _raise_for_marker(monkeypatch: pytest.MonkeyPatch, marker: str) -> None:
    real = Path.expanduser

    def expanduser(self: Path) -> Path:
        if marker in str(self):
            raise RuntimeError("Could not determine home directory.")
        return real(self)

    monkeypatch.setattr(Path, "expanduser", expanduser)


def test_an_older_core_refuses_an_unexpandable_root_as_value_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """memtomem 0.7.9-0.7.16 has no ``TargetTierUnknown``: the floor still holds."""
    import memtomem.integrations.langgraph as lg

    monkeypatch.delattr(lg, "TargetTierUnknown")
    _raise_for_marker(monkeypatch, "marker-3983")

    with pytest.raises(ValueError) as exc_info:
        MemtomemPipelineStore(tmp_path / "marker-3983")

    assert type(exc_info.value) is ValueError
    assert "marker-3983" not in str(exc_info.value)


_OLDER_CORE_IMPORT = """
import sys
from pathlib import Path

import memtomem.integrations.langgraph as lg

del lg.TargetTierUnknown
real = Path.expanduser


def expanduser(self):
    if "marker-3983" in str(self):
        raise RuntimeError("Could not determine home directory.")
    return real(self)


Path.expanduser = expanduser
from langchain_memtomem import MemtomemPipelineStore

try:
    MemtomemPipelineStore(Path(sys.argv[1]) / "marker-3983")
except ValueError as exc:
    print(type(exc).__name__, "marker-3983" in str(exc))
"""


def test_the_package_imports_against_a_core_without_target_tier_unknown(
    tmp_path: Path,
) -> None:
    """The name is looked up when refusing, never when ``langchain_memtomem`` imports."""
    result = subprocess.run(
        [sys.executable, "-c", _OLDER_CORE_IMPORT, str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["ValueError", "False"]


def _resolve_raises(monkeypatch: pytest.MonkeyPatch, marker: str, exc: Exception) -> None:
    real = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if marker in str(self):
            raise exc
        return real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)


async def test_a_root_whose_resolution_fails_is_refused_without_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``norm_path`` keeps an unresolvable path as typed; a relative one is refused.

    A relative root under a deleted working directory is one such path: kept,
    it would land wherever the process stands when the store opens.
    """
    monkeypatch.chdir(tmp_path)
    _resolve_raises(monkeypatch, "marker-3983", FileNotFoundError(2, "gone"))

    with pytest.raises(Exception) as constructed:
        MemtomemPipelineStore("marker-3983")
    with pytest.raises(Exception) as opened:
        await MemtomemPipelineStore.open("marker-3983")

    for exc_info in (constructed, opened):
        assert type(exc_info.value).__name__ == "TargetTierUnknown"
        assert "marker-3983" not in str(exc_info.value)
    assert not (tmp_path / "marker-3983").exists()


def test_a_relative_root_whose_loop_fallback_fails_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Python 3.12's loop ``RuntimeError``, then ``realpath`` failing too: still refused."""
    import os

    monkeypatch.chdir(tmp_path)
    _resolve_raises(monkeypatch, "marker-3983", RuntimeError("Symlink loop"))
    real_realpath = os.path.realpath

    def realpath(path, *args, **kwargs):
        if "marker-3983" in os.fspath(path):
            raise FileNotFoundError(2, "gone")
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", realpath)

    with pytest.raises(Exception) as exc_info:
        MemtomemPipelineStore("marker-3983")

    assert type(exc_info.value).__name__ == "TargetTierUnknown"
    assert "marker-3983" not in str(exc_info.value)


def test_a_symlink_loop_root_is_still_normalised_as_before(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Python 3.12's ``resolve`` raises ``RuntimeError`` for a loop; ``norm_path`` answers it.

    Its answer there is ``os.path.realpath``'s, stubbed to a path unlike the
    input, so a store that kept the input as typed fails here.
    """
    import os

    _resolve_raises(monkeypatch, "marker-3983", RuntimeError("Symlink loop"))
    answer = str(tmp_path.resolve() / "realpath-answer")
    real_realpath = os.path.realpath

    def realpath(path, *args, **kwargs):
        if "marker-3983" in os.fspath(path):
            return answer
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", realpath)

    store = MemtomemPipelineStore(tmp_path / "marker-3983")

    assert store.root == Path(answer)
