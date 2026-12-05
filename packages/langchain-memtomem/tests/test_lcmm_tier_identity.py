"""#3268: a root is judged by the registered tier whose directory holds it.

A shared tier registered inside a local one is spelled as the local tier, and a
differently cased spelling of a registered tier that does not exist yet cannot
be told apart from it. Opening a store at either is refused before anything is
created.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from langchain_memtomem import MemtomemPipelineStore


def _register(home: Path, *tiers: Path) -> None:
    (home / ".memtomem").mkdir(parents=True, exist_ok=True)
    (home / ".memtomem" / "config.json").write_text(
        json.dumps({"indexing": {"project_memory_dirs": [str(t) for t in tiers]}})
    )


async def test_a_root_in_a_shared_tier_nested_in_a_local_one_is_refused(
    isolated_home: Path, tmp_path: Path
) -> None:
    local = tmp_path / "proj" / ".memtomem" / "memories.local"
    shared = local / "child" / ".memtomem" / "memories"
    shared.mkdir(parents=True)
    _register(isolated_home, local, shared)

    for consent in (False, True):
        with pytest.raises(Exception) as exc_info:
            await MemtomemPipelineStore.open(shared / "app-store", confirm_project_shared=consent)
        assert type(exc_info.value).__name__ == "TierWouldNotRoundTrip"
    assert not (shared / "app-store").exists()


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
    """Positive control for the two refusals above."""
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
