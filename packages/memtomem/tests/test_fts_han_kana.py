"""Japanese and Chinese runs are keyword-indexed as character pairs under ``unicode61``.

``unicode61`` reads a run of Han or kana as one word, so before the pairs a
query found a run only from its first character.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from helpers import make_chunk
from memtomem.config import StorageConfig
from memtomem.storage import fts_tokenizer
from memtomem.storage.fts_tokenizer import _HAN_KANA_RUN_RE, _MAX_HAN_KANA_TERMS, tokenize_for_fts
from memtomem.storage.sqlite_backend import SqliteBackend

JA = "東京都の人口は約1400万人です。"
ZH = "数据库备份每天凌晨运行。"
MIXED = "本番のRedis設定を変更した。"
KO = "이순신(李舜臣)은 임진왜란 때 수군을 이끌었다."


@pytest.fixture
async def store(tmp_path):
    backend = SqliteBackend(StorageConfig(sqlite_path=tmp_path / "h.db"), dimension=0)
    await backend.initialize()
    yield backend
    await backend.close()


async def _found(store, query: str) -> set[str]:
    return {r.chunk.content for r in await store.bm25_search(query, top_k=10)}


def _fts_content(store) -> list[str]:
    rows = store._get_db().execute("SELECT content FROM chunks_fts ORDER BY rowid")
    return [row[0] for row in rows]


def _write_unsplit(store, *chunks) -> None:
    """Leave the rows as a release before the pairs wrote them."""
    db = store._get_db()
    for chunk in chunks:
        db.execute(
            "UPDATE chunks_fts SET content = ? "
            "WHERE rowid = (SELECT rowid FROM chunks WHERE id = ?)",
            (chunk.retrieval_content, str(chunk.id)),
        )
    db.commit()


@pytest.mark.parametrize(
    "query, expected",
    [
        ("人口", JA),
        ("東京の人口は？", JA),
        ("备份什么时候运行？", ZH),
        ("Redis", MIXED),
        ("設定", MIXED),
        ("Redis設定", MIXED),
        # One character, at the end of its run.
        ("約", JA),
    ],
)
async def test_a_query_finds_the_middle_of_a_run(store, query, expected):
    await store.upsert_chunks(
        [make_chunk(t, source=f"{i}.md") for i, t in enumerate((JA, ZH, MIXED))]
    )
    assert expected in await _found(store, query)


async def test_all_pairs_of_a_word_are_required_before_any_of_them(store):
    whole, part = "設定方法の一覧", "設定だけを変更"
    await store.upsert_chunks([make_chunk(whole, source="a.md"), make_chunk(part, source="b.md")])
    assert await _found(store, "設定方法") == {whole}
    # Nothing holds every pair of this one, so any pair will do.
    assert await _found(store, "設定手順") == {whole, part}


async def test_an_edited_chunk_and_a_rebuild_write_pairs(store):
    chunk = make_chunk("placeholder", source="a.md")
    await store.upsert_chunks([chunk])
    chunk.content = JA
    await store.upsert_chunks([chunk])
    assert await _found(store, "人口") == {JA}

    _write_unsplit(store, chunk)
    assert await _found(store, "人口") == set()
    assert await store.rebuild_fts() == 1
    assert await _found(store, "人口") == {JA}


@pytest.mark.parametrize(
    "query", ["東京都", "東京都の人口は約1400万人です", "東京都の人口は約 時刻", "Redis設定を変"]
)
async def test_rows_written_before_the_pairs_still_match_as_typed(store, query):
    chunks = [make_chunk(JA, source="a.md"), make_chunk("Redis設定を変更した。", source="b.md")]
    await store.upsert_chunks(chunks)
    _write_unsplit(store, *chunks)

    typed = tokenize_for_fts(query, for_query=True, use_or=True, split_han_kana=False)
    sql = (
        "SELECT c.content FROM chunks_fts f JOIN chunks c ON c.rowid = f.rowid "
        "WHERE chunks_fts MATCH ?"
    )
    before = {row[0] for row in store._get_db().execute(sql, (typed,))}
    assert before, "the case must match something to say anything"
    assert before <= await _found(store, query)


@pytest.mark.parametrize("text", [KO, "예산 회의 메모", "retry with backoff", "naïve café"])
def test_korean_and_latin_text_is_indexed_unchanged(text):
    assert tokenize_for_fts(text) == text


@pytest.mark.parametrize("query", ["예산을 결정했다", "retry node-exporter AND", "이순신 장군"])
@pytest.mark.parametrize("use_or", [False, True])
def test_korean_and_latin_queries_are_unchanged(query, use_or):
    assert tokenize_for_fts(query, for_query=True, use_or=use_or) == tokenize_for_fts(
        query, for_query=True, use_or=use_or, split_han_kana=False
    )


async def test_han_quoted_in_korean_text_is_still_found(store):
    await store.upsert_chunks([make_chunk(KO)])
    assert await _found(store, "李舜臣") == {KO}


def test_a_kiwipiepy_store_gets_no_pairs_when_it_falls_back(monkeypatch):
    monkeypatch.setattr(fts_tokenizer, "_kiwi_unavailable", True)
    assert tokenize_for_fts(JA, tokenizer="kiwipiepy") == JA
    assert tokenize_for_fts("東京都", for_query=True, tokenizer="kiwipiepy") == "東京都*"


def test_a_pasted_page_adds_a_bounded_number_of_terms():
    page = "".join(chr(0x4E00 + i) for i in range(5000))
    body = tokenize_for_fts(f"{page} {page[::-1]}", for_query=True, use_or=True)
    # Both words as typed, and the pairs the budget allows.
    assert len(body.split(" OR ")) == _MAX_HAN_KANA_TERMS + 2


def test_every_listed_character_is_a_letter_to_unicode61():
    """A character FTS5 reads as a separator would make a pair that matches wrongly."""
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(a, tokenize='unicode61')")
    db.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, instance)")
    listed = [c for c in range(0x3000, 0x323B0) if _HAN_KANA_RUN_RE.match(chr(c))]
    assert len(listed) > 90_000
    db.executemany("INSERT INTO t(rowid, a) VALUES (?, ?)", [(c, f"x{chr(c)}x") for c in listed])
    split = db.execute("SELECT doc FROM v GROUP BY doc HAVING count(*) > 1").fetchall()
    assert [hex(row[0]) for row in split] == []


@pytest.mark.parametrize(
    "query", ["設定_", "_設定", "「設定」", "設定(foo)", "AND設定", '設"定', "カ゛"]
)
async def test_punctuation_around_a_run_is_not_a_syntax_error(store, query):
    await store.upsert_chunks([make_chunk("設定 foo AND カ")])
    assert await _found(store, query)


async def test_a_file_name_is_matched_as_typed(store):
    """The name column holds names as written, so pairs must not reach it."""
    await store.upsert_chunks([make_chunk("unrelated", source="方法.md")])
    assert await _found(store, "設定方法") == set()
    assert await _found(store, "方法") == {"unrelated"}


async def test_a_separator_inside_a_word_is_not_a_required_term(store):
    """``_`` holds no word, so requiring it left only the row matched as typed."""
    old, new = (make_chunk("設定_方法一覧", source=f"{name}.md") for name in ("old", "new"))
    partial = make_chunk("設定だけ", source="partial.md")
    await store.upsert_chunks([old, new, partial])
    _write_unsplit(store, old)
    results = await store.bm25_search("設定_方法一覧", top_k=10)
    assert {r.chunk.id for r in results} == {old.id, new.id}


@pytest.mark.parametrize("query", ["設定方法 *", "* 設定方法", "設定方法 _ の一覧", "設定方法 ！"])
async def test_a_word_of_punctuation_is_not_a_required_term(store, query):
    whole, part = "設定方法 の一覧", "設定だけ"
    await store.upsert_chunks([make_chunk(whole, source="a.md"), make_chunk(part, source="b.md")])
    assert await _found(store, query) == {whole}


@pytest.mark.parametrize(
    "query, text",
    [
        # The chunk is split and the query alone would not be, by its Hangul.
        ("이순신(李舜臣)", "이순신(李舜臣) 日本語"),
        ("설정方法", "설정方法があります"),
        # The other way round: the chunk is not split.
        ("李舜臣", KO),
    ],
)
async def test_a_query_finds_its_own_text_on_both_sides_of_the_hangul_rule(store, query, text):
    await store.upsert_chunks([make_chunk(text)])
    assert await _found(store, query) == {text}


async def test_an_emoji_beside_a_run_is_still_required(store):
    """``unicode61`` indexes this one, so FTS5 decides, not a list here."""
    marked, bare = "設定方法 🤖", "設定方法"
    await store.upsert_chunks([make_chunk(marked, source="a.md"), make_chunk(bare, source="b.md")])
    assert await _found(store, "設定方法 🤖") == {marked}
    assert await _found(store, "設定方法🤖") == {marked}


async def test_a_new_row_with_every_word_can_replace_an_old_partial_match(store):
    """The limit ``docs/guides/configuration.md`` states for a store not yet rebuilt."""
    old = make_chunk("東京都の人口", source="old.md")
    await store.upsert_chunks([old])
    _write_unsplit(store, old)
    assert await _found(store, "東京都 時刻") == {old.content}
    await store.upsert_chunks([make_chunk("新東京都の話 時刻", source="new.md")])
    assert await _found(store, "東京都 時刻") == {"新東京都の話 時刻"}


def test_the_transition_review_tool_finds_split_rows(tmp_path):
    """It builds its own MATCH, so it has to know how runs are written."""
    tool = Path(__file__).parents[3] / "tools/cpu-embedding/transition_review.py"
    spec = importlib.util.spec_from_file_location("transition_review", tool)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    queries = [f"질의{i}" for i in range(40)] + [f"query{i}" for i in range(39)] + ["Redis設定"]
    queries += [f"질의 mixed{i}" for i in range(20)]
    with closing(sqlite3.connect(tmp_path / "original.db")) as db:
        db.execute("CREATE TABLE query_history(query_text)")
        db.executemany("INSERT INTO query_history VALUES (?)", [(q,) for q in queries])
        db.execute("CREATE TABLE chunks(id, source_file, start_line, end_line)")
        db.execute("INSERT INTO chunks VALUES ('c1', 'a.md', 1, 1)")
        db.execute("CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file)")
        db.execute(
            "INSERT INTO chunks_fts(rowid, content) VALUES (1, ?)", (tokenize_for_fts(MIXED),)
        )
        # A file name holding one pair is not a match for the text.
        db.execute("INSERT INTO chunks VALUES ('c2', 'b.md', 1, 1)")
        db.execute("INSERT INTO chunks_fts(rowid, content, source_file) VALUES (2, 'x', '設定')")
        db.commit()
    (tmp_path / "manifest.json").write_text(
        json.dumps({"sources": [{"source": f, "copy": f"copy/{f}"} for f in ("a.md", "b.md")]})
    )
    (tmp_path / "preflight.json").write_text(
        json.dumps({"sources": [{"source": f, "status": "ready"} for f in ("a.md", "b.md")]})
    )
    umask = os.umask(0o077)
    try:
        module.prepare(tmp_path)
    finally:
        os.umask(umask)
    rows = json.loads((tmp_path / "queries.json").read_text(encoding="utf-8"))["queries"]
    found = {row["text"]: [c["chunk_id"] for c in row["candidates"]] for row in rows}
    assert found["Redis設定"] == ["c1"]


async def test_a_listed_character_python_does_not_know_is_still_a_word(store):
    """SQLite counts it as a letter whatever this Python's Unicode version says."""
    text = "\U0002a6e0\U0002a6e1"
    assert not text.isalnum()
    await store.upsert_chunks([make_chunk(text)])
    assert await _found(store, text) == {text}
