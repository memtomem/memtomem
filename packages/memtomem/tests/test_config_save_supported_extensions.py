"""A saved ``indexing.supported_extensions`` survives a later, unrelated save.

The field is a ``frozenset``; ``_json_default`` used to fall back to ``str()`` and
write its repr, which the next load comma-split into unmatchable extensions.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from memtomem.config import (
    FIELD_CONSTRAINTS,
    _split_scalar_list_string,
    coerce_and_validate,
    save_config_overrides,
)
from memtomem.config_signature import build_fresh_config

from .test_config_profile_persistence import home as home, write_config


@pytest.mark.parametrize("saved", [[".md", ".py"], [".go"]])
def test_unrelated_save_keeps_the_custom_extension_list(home: Path, saved: list[str]) -> None:
    mem_dir = home / "notes"
    mem_dir.mkdir()
    path = write_config(
        home, {"indexing": {"memory_dirs": [str(mem_dir)], "supported_extensions": saved}}
    )
    cfg = build_fresh_config(migrate=False)
    assert cfg.indexing.supported_extensions == frozenset(saved)

    cfg.search.default_top_k = 17
    save_config_overrides(cfg)

    on_disk = json.loads(path.read_text(encoding="utf-8"))["indexing"]
    assert on_disk["supported_extensions"] == sorted(saved)
    reloaded = build_fresh_config(migrate=False)
    assert reloaded.indexing.supported_extensions == frozenset(saved)
    # Before the fix the whole [indexing] section could be dropped on reload.
    assert [p.expanduser() for p in reloaded.indexing.memory_dirs] == [mem_dir]


@pytest.mark.parametrize(
    "written,expected",
    [
        ("frozenset({'.go'})", {".go"}),
        # Same load-time processing as a JSON array: case folded, reserved dropped.
        ("frozenset({'.MD', '.lock'})", {".md"}),
    ],
)
def test_a_repr_saved_by_an_earlier_version_loads_as_its_list(
    home: Path, written: str, expected: set[str]
) -> None:
    write_config(home, {"indexing": {"supported_extensions": written}})
    cfg = build_fresh_config(migrate=False)
    assert cfg.indexing.supported_extensions == frozenset(expected)


@pytest.mark.parametrize(
    "written,expected",
    [
        ("frozenset()", set()),
        ("frozenset({'.md', '.py'})", {".md", ".py"}),
    ],
)
def test_the_loader_reads_an_empty_or_set_repr_as_saved(
    home: Path, written: str, expected: set[str]
) -> None:
    # An empty repr must stay empty (it indexed nothing), not widen to defaults.
    write_config(home, {"indexing": {"supported_extensions": written}})
    assert build_fresh_config(migrate=False).indexing.supported_extensions == frozenset(expected)


@pytest.mark.parametrize(
    "value",
    [
        "frozenset({[]})",
        "frozenset({1, 2})",
        "frozenset({__import__('os')})",
        "frozenset({'a'",
        "frozenset({" + "9" * 320 + "+0j})",
    ],
)
def test_a_malformed_repr_takes_normal_parsing_without_raising(value: str) -> None:
    constraint = FIELD_CONSTRAINTS["indexing.supported_extensions"]
    assert coerce_and_validate(value, constraint, for_write=False) == _split_scalar_list_string(
        value
    )


@pytest.mark.parametrize(
    "key,value,expected",
    [
        ("indexing.exclude_patterns", "frozenset({'*'})", ["frozenset({'*'})"]),
        ("indexing.exclude_patterns", "set()", ["set()"]),
    ],
)
def test_other_list_fields_do_not_read_a_set_repr(key: str, value: str, expected: list) -> None:
    assert coerce_and_validate(value, FIELD_CONSTRAINTS[key], for_write=False) == expected


def test_write_surfaces_do_not_read_a_set_repr() -> None:
    constraint = FIELD_CONSTRAINTS["indexing.supported_extensions"]
    with pytest.raises(ValueError):
        coerce_and_validate("frozenset({'.md'})", constraint, for_write=True)
