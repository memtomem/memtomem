"""Japanese and Chinese runs are keyword-indexed as character pairs under ``unicode61``.

``unicode61`` reads a run of Han or kana as one word, so before the pairs a
query found a run only from its first character.
"""

from __future__ import annotations

import sqlite3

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
