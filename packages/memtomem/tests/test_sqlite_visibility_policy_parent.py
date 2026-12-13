"""The visibility SQL builders keep emitting the text they emitted before ``policy_parent_sql`` (#3923).

``policy_parent_sql`` spells the parent key a policy-origin row is judged by. The three
visibility builders now call it instead of spelling the ``substr`` themselves, and the rekey of
legacy source keys asks SQLite for the same expression. Other storage queries still spell the
cut on their own. The expected text below was printed by the
builders before they were changed, so a refactor that alters a character fails here.
"""

from __future__ import annotations

import pytest

from memtomem.storage import sqlite_visibility as v

NESTED = "(SELECT x.source_file FROM x)"

EXPECTED = {
    "visible_source_c": (
        "(NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=c.source_file) AND NOT"
        " EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=c.source_file) AN"
        "D (c.origin IS NULL OR c.origin <> 'consolidation_policy' OR (NOT EXISTS (SELECT 1 F"
        "ROM held_sources h WHERE h.source_file=substr(c.source_file, 1, length(c.source_file"
        ") - length('.consolidated.md'))) AND NOT EXISTS (SELECT 1 FROM pending_source_checks"
        " p WHERE p.source_file=substr(c.source_file, 1, length(c.source_file) - length('.con"
        "solidated.md'))))))"
    ),
    "visible_source_chunks": (
        "(NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=chunks.source_file) AN"
        "D NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=chunks.sourc"
        "e_file) AND (chunks.origin IS NULL OR chunks.origin <> 'consolidation_policy' OR (NO"
        "T EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=substr(chunks.source_file"
        ", 1, length(chunks.source_file) - length('.consolidated.md'))) AND NOT EXISTS (SELEC"
        "T 1 FROM pending_source_checks p WHERE p.source_file=substr(chunks.source_file, 1, l"
        "ength(chunks.source_file) - length('.consolidated.md'))))))"
    ),
    "not_withheld_c": (
        "(NOT EXISTS (SELECT 1 FROM held_sources w WHERE w.source_file=c.source_file AND w.re"
        "ason='redaction_blocked') AND (c.origin IS NULL OR c.origin <> 'consolidation_policy"
        "' OR NOT EXISTS (SELECT 1 FROM held_sources w WHERE w.source_file=substr(c.source_fi"
        "le, 1, length(c.source_file) - length('.consolidated.md')) AND w.reason='redaction_b"
        "locked')))"
    ),
    "not_withheld_chunks": (
        "(NOT EXISTS (SELECT 1 FROM held_sources w WHERE w.source_file=chunks.source_file AND"
        " w.reason='redaction_blocked') AND (chunks.origin IS NULL OR chunks.origin <> 'conso"
        "lidation_policy' OR NOT EXISTS (SELECT 1 FROM held_sources w WHERE w.source_file=sub"
        "str(chunks.source_file, 1, length(chunks.source_file) - length('.consolidated.md')) "
        "AND w.reason='redaction_blocked')))"
    ),
    "visible_path_column": (
        "(NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=chunks.source_file) AN"
        "D NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=chunks.sourc"
        "e_file) AND NOT (EXISTS (SELECT 1 FROM chunks o WHERE o.source_file=chunks.source_fi"
        "le AND o.origin='consolidation_policy') AND (EXISTS (SELECT 1 FROM held_sources h WH"
        "ERE h.source_file=substr(chunks.source_file, 1, length(chunks.source_file) - length("
        "'.consolidated.md'))) OR EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.sourc"
        "e_file=substr(chunks.source_file, 1, length(chunks.source_file) - length('.consolida"
        "ted.md'))))))"
    ),
    "visible_path_nested": (
        "(NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file=(SELECT x.source_file "
        "FROM x)) AND NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=("
        "SELECT x.source_file FROM x)) AND NOT (EXISTS (SELECT 1 FROM chunks o WHERE o.source"
        "_file=(SELECT x.source_file FROM x) AND o.origin='consolidation_policy') AND (EXISTS"
        " (SELECT 1 FROM held_sources h WHERE h.source_file=substr((SELECT x.source_file FROM"
        " x), 1, length((SELECT x.source_file FROM x)) - length('.consolidated.md'))) OR EXIS"
        "TS (SELECT 1 FROM pending_source_checks p WHERE p.source_file=substr((SELECT x.sourc"
        "e_file FROM x), 1, length((SELECT x.source_file FROM x)) - length('.consolidated.md'"
        "))))))"
    ),
}

BUILT = {
    "visible_source_c": lambda: v._visible_source_sql("c"),
    "visible_source_chunks": lambda: v._visible_source_sql("chunks"),
    "not_withheld_c": lambda: v._not_withheld_sql("c"),
    "not_withheld_chunks": lambda: v._not_withheld_sql("chunks"),
    "visible_path_column": lambda: v.visible_path_sql("chunks.source_file"),
    "visible_path_nested": lambda: v.visible_path_sql(NESTED),
}


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_a_builder_emits_the_text_it_emitted_before_the_shared_cut(name: str) -> None:
    assert BUILT[name]() == EXPECTED[name]


@pytest.mark.parametrize("builder", [v._visible_source_sql, v._not_withheld_sql])
def test_an_alias_that_is_not_a_fixed_table_spelling_is_refused(builder) -> None:
    with pytest.raises(ValueError):
        builder("c; DROP TABLE chunks")


def test_the_shared_cut_is_the_expression_the_builders_embed(monkeypatch) -> None:
    assert v.policy_parent_sql("chunks.source_file") == (
        "substr(chunks.source_file, 1, length(chunks.source_file) - length('.consolidated.md'))"
    )
    # A builder that stopped calling the helper but kept the same text would
    # pass the comparison above; with the helper replaced it must show it.
    monkeypatch.setattr(v, "policy_parent_sql", lambda path: f"CUT<{path}>")
    for name, expected in {
        "visible_source_chunks": "CUT<chunks.source_file>",
        "not_withheld_chunks": "CUT<chunks.source_file>",
        "visible_path_column": "CUT<chunks.source_file>",
        "visible_path_nested": f"CUT<{NESTED}>",
    }.items():
        assert expected in BUILT[name](), name
