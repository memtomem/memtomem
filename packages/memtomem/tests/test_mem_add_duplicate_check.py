"""``mem_add``'s duplicate warning judges stored-vector distance, not a search score.

The check used to run a search over the new note and keep results scoring in
``[0.90, 0.9999)``, reading the top as "self". That window only means something
on a dense-only store: with a reranker the scores are logits (the note itself
warned at 0.92, a real neighbour at 1.04 was dropped as "self"), and on the
default BM25+dense store they are RRF sums under 0.033, so it never fired.

These tests run a real SQLite stack with an embedder whose vectors are chosen per
note, so every dense score below is known in advance.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path

import pytest

from helpers import StubCtx
from memtomem.config import Mem2MemConfig
from memtomem.server.component_factory import Components, close_components, create_components

_DIM = 8


def _unit(*values: float) -> list[float]:
    padded = list(values) + [0.0] * (_DIM - len(values))
    norm = math.sqrt(sum(v * v for v in padded))
    return [v / norm for v in padded]


# Markers a note carries to pick its vector: plain words, since the chunker
# rewrites ``[[wikilinks]]`` before embedding. Storage scores ``1/(1+L2)``.
_VECTORS = {
    "vecmarkALPHA": _unit(1.0),
    "vecmarkNEAR": _unit(1.0, 0.03),  # L2 ~0.030 -> ~0.971
    "vecmarkMID": _unit(1.0, 0.0, 0.08),  # L2 ~0.080 -> ~0.926
    "vecmarkFAR": _unit(1.0, 0.25),  # L2 ~0.245 -> ~0.803
    "vecmarkABOVE": _unit(1.0, 0.0, 0.0, 0.1700),  # just above 0.85 (~0.856)
    "vecmarkBELOW": _unit(1.0, 0.0, 0.0, 0.1840),  # just below 0.85 (~0.846)
}
_QUERY_VECTOR = _unit(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0)


def _dense_score(a: str, b: str) -> float:
    l2 = math.sqrt(sum((x - y) ** 2 for x, y in zip(_VECTORS[a], _VECTORS[b])))
    return 1.0 / (1.0 + l2)


class _MarkerEmbedder:
    """Documents embed by marker; anything unmarked lands far from every marker.

    ``embed_query`` returns a vector orthogonal to all documents and counts its
    calls, so a query-side probe would find nothing and is detectable.
    """

    def __init__(self) -> None:
        self.query_calls = 0

    @property
    def dimension(self) -> int:
        return _DIM

    @property
    def model_name(self) -> str:
        return "marker-test"

    def _vector(self, text: str) -> list[float]:
        for marker, vector in _VECTORS.items():
            if marker in text:
                return vector
        digest = hashlib.sha256(text.encode()).digest()
        return _unit(0.0, 0.0, 0.0, *(1.0 + b for b in digest[:4]))

    async def embed_texts(self, texts, *, on_progress=None):
        return [self._vector(t) for t in texts]

    async def embed_query(self, query: str):
        self.query_calls += 1
        return list(_QUERY_VECTOR)

    async def close(self) -> None:
        pass


async def _stack(tmp_path: Path, *, dense: bool = True) -> tuple[Components, Path]:
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir(parents=True, exist_ok=True)
    config = Mem2MemConfig()
    config.storage.sqlite_path = tmp_path / "dup.db"
    config.indexing.memory_dirs = [mem_dir]
    config.embedding.provider = "onnx"
    config.embedding.model = "marker-test"
    config.embedding.dimension = _DIM
    config.search.enable_dense = dense
    config.rerank.enabled = False
    config.llm.enabled = False

    import memtomem.config as _cfg
    from memtomem.runtime import components as _factory

    saved = (_cfg.load_config_d, _cfg.load_config_overrides, _factory.create_embedder)
    _cfg.load_config_d = lambda c: None
    _cfg.load_config_overrides = lambda c: None
    _factory.create_embedder = lambda _c: _MarkerEmbedder()
    try:
        comp = await create_components(config)
    finally:
        _cfg.load_config_d, _cfg.load_config_overrides, _factory.create_embedder = saved
    return comp, mem_dir


@pytest.fixture
async def stack(tmp_path, monkeypatch):
    from helpers import isolate_memtomem_env

    isolate_memtomem_env(monkeypatch)
    comp, mem_dir = await _stack(tmp_path)
    try:
        yield comp, mem_dir
    finally:
        await close_components(comp)


async def _add(comp: Components, content: str, **kwargs) -> str:
    from memtomem.server.context import AppContext
    from memtomem.server.tools.memory_crud import mem_add

    ctx = StubCtx(AppContext.from_components(comp))
    return await mem_add(content=content, ctx=ctx, **kwargs)  # type: ignore[arg-type]


def _note(marker: str, words: str) -> str:
    return f"{words} {marker} — a note long enough to pass the length gate."


def _warned(result: str) -> list[str]:
    _, sep, tail = result.partition("⚠ Similar memories found:")
    if not sep:
        return []
    return [line.strip() for line in tail.splitlines() if line.strip().startswith("- (")]


class TestSelfIsNeverAWarning:
    @pytest.mark.asyncio
    async def test_a_note_into_an_empty_store_warns_about_nothing(self, stack):
        comp, _ = stack
        result = await _add(comp, _note("vecmarkALPHA", "Deploys bake five minutes"), file="a.md")
        assert "Chunks indexed: 1" in result
        assert _warned(result) == []

    @pytest.mark.asyncio
    async def test_more_new_chunks_than_probes_are_all_excluded(self, stack, monkeypatch):
        """Every chunk of the write is "self", not only the ones that probe."""
        from memtomem.server.tools import memory_crud

        monkeypatch.setattr(memory_crud, "_DUPLICATE_PROBES", 2)
        comp, _ = stack
        sections = "\n\n".join(
            f"### Part {i}\n\n" + _note("vecmarkALPHA", f"Section {i} of one long write " * 20)
            for i in range(10)
        )
        result = await _add(comp, sections, title="Long", file="long.md")
        indexed = int(result.split("Chunks indexed: ")[1].split("\n")[0])
        assert indexed > memory_crud._DUPLICATE_PROBES, result
        assert _warned(result) == []


class TestRealNeighboursAreReported:
    @pytest.mark.asyncio
    async def test_a_byte_identical_note_in_another_file_is_reported(self, stack):
        """Score 1.0 used to fall outside ``< 0.9999`` and read as the note itself."""
        comp, _ = stack
        body = _note("vecmarkALPHA", "Deploys bake five minutes")
        await _add(comp, body, title="First", file="first.md")
        result = await _add(comp, body, title="Second", file="second.md")
        warned = _warned(result)
        assert len(warned) == 1, result
        assert warned[0].startswith("- (dense 1.00) ")

    @pytest.mark.asyncio
    async def test_retitled_repost_below_cutoff(self, stack):
        comp, _ = stack
        body = "Deploys bake five minutes before the next rollout."
        # Only the headings carry markers, so changing title lowers the score.
        await _add(comp, body, title="vecmarkALPHA", file="first.md")
        await _add(comp, body.replace("five", "ten"), title="vecmarkALPHA", file="other.md")
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        (warning,) = _warned(result)
        assert "five minutes" in warning
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_inline_heading_repost_below_cutoff(self, stack):
        comp, _ = stack
        body = "Deploys bake five minutes before the next rollout."
        await _add(comp, f"## vecmarkALPHA\n\n{body}", file="first.md")
        result = await _add(comp, f"## vecmarkFAR\n\n{body}", file="second.md")
        (warning,) = _warned(result)
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("heading", "inline_title"),
        [
            ("# Exceptions", False),
            ("## Exceptions", False),
            ("### Exceptions", False),
            pytest.param("## vecmarkALPHA", False, id="repeated-title"),
            pytest.param("## vecmarkALPHA", True, id="repeated-inline-title"),
        ],
    )
    async def test_opening_section_alone_is_not_a_repost(self, stack, heading, inline_title):
        comp, mem_dir = stack
        # Keep the internal heading in its own chunk even for this short fixture.
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout."
        longer = body + f"\n\n{heading}\n\nEmergency fixes can go out immediately."
        if inline_title:
            await _add(comp, f"## vecmarkALPHA\n\n{longer}", file="first.md")
        else:
            await _add(comp, longer, title="vecmarkALPHA", file="first.md")
        assert await comp.storage.count_chunks_by_source(mem_dir / "first.md") == 2
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("successor", "kwargs", "chunks"),
        [
            ("Inventory is checked every Monday.", {"title": "Stock"}, 2),
            ("Inventory is checked every Monday.", {"title": "vecmarkALPHA"}, 2),
            pytest.param("## Stock", {}, 2, id="heading-only"),
            pytest.param(
                "### Inventory\n\nCheck every Monday.", {"title": "Stock"}, 3, id="split-body"
            ),
            pytest.param(
                "Check every Monday.", {"title": "Stock", "tags": ["ops"]}, 2, id="tagged"
            ),
            pytest.param(
                "### Inventory\n\nCheck every Monday.",
                {"title": "Stock", "tags": ["ops"]},
                2,
                id="tagged-subheading",
            ),
        ],
    )
    async def test_next_entry_in_same_file_does_not_hide_a_repost(
        self, stack, successor, kwargs, chunks
    ):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout."
        await _add(comp, body, title="vecmarkALPHA", file="day.md")
        await _add(comp, successor, file="day.md", **kwargs)
        assert await comp.storage.count_chunks_by_source(mem_dir / "day.md") == chunks
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        (warning,) = _warned(result)
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_tagged_subheading_successor_with_default_min_chunk_tokens(self, stack):
        comp, mem_dir = stack
        body = "Deploys bake five minutes before the next rollout."
        await _add(comp, body, title="vecmarkALPHA", file="day.md")
        await _add(
            comp,
            "### Inventory\n\nCheck every Monday.",
            title="Stock",
            tags=["ops"],
            file="day.md",
        )
        assert await comp.storage.count_chunks_by_source(mem_dir / "day.md") == 2
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        (warning,) = _warned(result)
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("first_body", "repost_body"),
        [
            pytest.param(
                "See [[Deploy Policy]] before rolling out the release.",
                "See [[Deploy Policy]] before rolling out the release.",
                id="both-wikilink",
            ),
            pytest.param(
                "See [[Deploy Policy|the deploy policy]] before rolling out the release.",
                "See [[Deploy Policy|the deploy policy]] before rolling out the release.",
                id="aliased-wikilink",
            ),
            pytest.param(
                "See [[Deploy Policy]] before rolling out the release.",
                "See Deploy Policy before rolling out the release.",
                id="stored-wikilink-plain-repost",
            ),
            pytest.param(
                "See Deploy Policy before rolling out the release.",
                "See [[Deploy Policy]] before rolling out the release.",
                id="stored-plain-wikilink-repost",
            ),
            pytest.param(
                "## vecmarkALPHA\n\nSee [[Deploy Policy]] before rolling out the release.",
                "## vecmarkFAR\n\nSee [[Deploy Policy]] before rolling out the release.",
                id="inline-heading-wikilink",
            ),
        ],
    )
    async def test_wikilink_repost_below_cutoff(self, stack, first_body, repost_body):
        comp, _ = stack
        kwargs = {} if first_body.startswith("## ") else {"title": "vecmarkALPHA"}
        await _add(comp, first_body, file="first.md", **kwargs)
        repost_kwargs = {} if repost_body.startswith("## ") else {"title": "vecmarkFAR"}
        result = await _add(comp, repost_body, file="second.md", **repost_kwargs)
        (warning,) = _warned(result)
        assert "before rolling out" in warning
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_repost_lookup_failure_keeps_other_warnings(self, stack, monkeypatch):
        from memtomem.errors import StorageError

        comp, mem_dir = stack
        body = "Deploys bake five minutes before the next rollout."
        await _add(comp, body, title="vecmarkFAR", file="working.md")
        await _add(comp, body, title="vecmarkFAR", file="broken.md")

        real_get_windows = comp.storage.get_context_windows
        broken_source = (mem_dir / "broken.md").resolve()
        broken_calls = 0

        async def fail_for_broken(source_file, *args, **kwargs):
            nonlocal broken_calls
            if Path(source_file).resolve() == broken_source:
                broken_calls += 1
                raise StorageError("window lookup failed")
            return await real_get_windows(source_file, *args, **kwargs)

        monkeypatch.setattr(comp.storage, "get_context_windows", fail_for_broken)
        result = await _add(comp, body, title="vecmarkALPHA", file="second.md")
        assert broken_calls == 1
        (warning,) = _warned(result)
        assert "Deploys bake five minutes" in warning
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_file_tags_do_not_turn_an_internal_h2_into_a_successor(self, stack):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        path = mem_dir / "first.md"
        path.write_text("---\ntags: [ops]\n---\n", encoding="utf-8")
        body = "Deploys bake five minutes before the next rollout."
        await _add(
            comp,
            body + "\n\n## Exceptions\n\nSkip emergencies.",
            title="vecmarkALPHA",
            file=path.name,
        )
        chunks = await comp.storage.list_chunks_by_source(path)
        assert [c.metadata.tags for c in chunks[-2:]] == [("ops",), ("ops",)]
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    async def test_file_tags_do_not_turn_an_internal_subheading_into_a_successor(self, stack):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        path = mem_dir / "first.md"
        path.write_text("---\ntags: [ops]\n---\n", encoding="utf-8")
        body = "Deploys bake five minutes before the next rollout."
        await _add(
            comp,
            body + "\n\n### Exceptions\n\nSkip emergencies.",
            title="vecmarkALPHA",
            file=path.name,
        )
        chunks = await comp.storage.list_chunks_by_source(path)
        assert [c.metadata.tags for c in chunks[-2:]] == [("ops",), ("ops",)]
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("opening", "rest"),
        [
            pytest.param("", '### Exceptions\n\n> tags: ["ops"]', id="adjacent"),
            pytest.param(
                "", '### Exceptions\n\n#### Rollback\n\n> tags: ["ops"]', id="empty-parent"
            ),
            pytest.param("", '### Empty\n\n### Exceptions\n\n> tags: ["ops"]', id="empty-sibling"),
            # Kept whole, such a section ends before its trailing blank line.
            pytest.param(
                "\n\n```\n" + "deploy --wait five\n" * 150 + "```",
                '### Exceptions\n\n> tags: ["ops"]',
                id="after-a-long-code-block",
            ),
        ],
    )
    async def test_a_tagged_internal_subheading_is_not_a_successor(self, stack, opening, rest):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout." + opening
        await _add(
            comp, f"{body}\n\n{rest}\n\nSkip emergencies.", title="vecmarkALPHA", file="first.md"
        )
        chunks = await comp.storage.list_chunks_by_source(mem_dir / "first.md")
        assert [c.metadata.tags for c in chunks] == [()] * (len(chunks) - 1) + [("ops",)]
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    async def test_a_subheading_tagged_later_is_not_a_successor(self, stack):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout."
        await _add(
            comp,
            f"{body}\n\n### Exceptions\n\nSkip emergencies.",
            title="vecmarkALPHA",
            file="first.md",
        )
        _, internal = await comp.storage.list_chunks_by_source(mem_dir / "first.md")
        db = comp.storage._get_db()
        db.execute("UPDATE chunks SET tags=? WHERE id=?", ('["ops"]', str(internal.id)))
        db.commit()
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("newline", ["\r\n", "\r"])
    async def test_a_repost_with_other_line_endings_is_reported(self, stack, newline):
        comp, _ = stack
        body = "Deploys bake five minutes\nbefore the next rollout."
        await _add(comp, body, title="vecmarkALPHA", file="first.md")
        result = await _add(comp, body.replace("\n", newline), title="vecmarkFAR", file="second.md")
        (warning,) = _warned(result)
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_internal_subheading_with_writer_timestamp_is_not_a_successor(self, stack):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout."
        longer = (
            body + "\n\n### Exceptions\n\n> created: 2026-01-01T00:00:00+00:00\n\nSkip emergencies."
        )
        await _add(comp, longer, title="vecmarkALPHA", file="first.md")
        assert await comp.storage.count_chunks_by_source(mem_dir / "first.md") == 2
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        assert not _warned(result), result

    @pytest.mark.asyncio
    async def test_internal_heading_with_writer_timestamp_looks_like_an_entry(self, stack):
        comp, mem_dir = stack
        comp.config.indexing.min_chunk_tokens = 0
        body = "Deploys bake five minutes before the next rollout."
        longer = (
            body + "\n\n## Exceptions\n\n> created: 2026-01-01T00:00:00+00:00\n\nSkip emergencies."
        )
        await _add(comp, longer, title="vecmarkALPHA", file="first.md")
        assert await comp.storage.count_chunks_by_source(mem_dir / "first.md") == 2
        result = await _add(comp, body, title="vecmarkFAR", file="second.md")
        (warning,) = _warned(result)
        assert "(dense 0.80)" in warning

    @pytest.mark.asyncio
    async def test_threshold_is_on_the_dense_score(self, stack):
        from memtomem.server.tools.memory_crud import _DUPLICATE_DENSE_MIN

        assert _DUPLICATE_DENSE_MIN == 0.85
        assert 0.85 < _dense_score("vecmarkALPHA", "vecmarkABOVE") < 0.86
        assert 0.84 < _dense_score("vecmarkALPHA", "vecmarkBELOW") < 0.85
        comp, _ = stack
        await _add(comp, _note("vecmarkABOVE", "Above neighbour"), title="Above", file="a.md")
        await _add(comp, _note("vecmarkBELOW", "Below neighbour"), title="Below", file="b.md")
        result = await _add(comp, _note("vecmarkALPHA", "The new note"), title="New", file="x.md")
        warned = _warned(result)
        assert len(warned) == 1, result
        assert "Above neighbour" in warned[0]
        assert f"(dense {_dense_score('vecmarkALPHA', 'vecmarkABOVE'):.2f})" in warned[0]
        assert "%" not in result

    @pytest.mark.asyncio
    async def test_expired_rows_cannot_crowd_out_a_valid_neighbour(self, stack):
        """Validity is judged after ``dense_search``'s LIMIT, so the pool widens."""
        comp, mem_dir = stack
        expired = mem_dir / "expired.md"
        expired.write_text(
            "---\nvalid_to: 2000-01-01\n---\n\n"
            + "\n\n".join(
                f"## Old {i}\n\n" + _note("vecmarkNEAR", f"Expired twin {i}") for i in range(12)
            ),
            encoding="utf-8",
        )
        await comp.index_engine.index_file(expired)
        await _add(comp, _note("vecmarkMID", "Still valid"), title="Valid", file="v.md")
        result = await _add(comp, _note("vecmarkALPHA", "The new note"), title="New", file="x.md")
        warned = _warned(result)
        assert [w for w in warned if "Expired twin" in w] == [], result
        assert any("Still valid" in w for w in warned), result

    @pytest.mark.asyncio
    async def test_a_pool_that_stays_full_widens_only_once(self, stack, monkeypatch):
        comp, mem_dir = stack
        expired = mem_dir / "expired.md"
        expired.write_text(
            "---\nvalid_to: 2000-01-01\n---\n\n"
            + "\n\n".join(
                f"## Old {i}\n\n" + _note("vecmarkNEAR", f"Expired twin {i}") for i in range(40)
            ),
            encoding="utf-8",
        )
        await comp.index_engine.index_file(expired)
        pools: list[int] = []
        real = comp.storage.dense_search

        async def spy(embedding, top_k=20, **kwargs):
            pools.append(top_k)
            return await real(embedding, top_k=top_k, **kwargs)

        monkeypatch.setattr(comp.storage, "dense_search", spy)
        result = await _add(comp, _note("vecmarkALPHA", "The new note"), title="New", file="x.md")
        assert _warned(result) == [], result
        # One probe: 3 neighbours + 1 excluded self, then one 4x retry.
        assert pools == [4, 16]


class TestScopeOfTheCheck:
    @pytest.mark.asyncio
    async def test_a_system_namespace_neighbour_is_not_reported(self, stack):
        comp, _ = stack
        await _add(
            comp,
            _note("vecmarkALPHA", "Archived copy"),
            title="Old",
            file="old.md",
            namespace="archive:old",
        )
        result = await _add(comp, _note("vecmarkALPHA", "Fresh copy"), title="New", file="new.md")
        assert _warned(result) == [], result

    @pytest.mark.asyncio
    async def test_the_check_runs_no_search_and_embeds_no_query(self, stack, monkeypatch):
        """No search score, rerank, modifier or rescue can reach the threshold."""
        comp, _ = stack

        async def _no_search(*args, **kwargs):
            raise AssertionError("the duplicate check must not run a search")

        await _add(comp, _note("vecmarkALPHA", "First"), title="First", file="1.md")
        monkeypatch.setattr(comp.search_pipeline, "search", _no_search)
        embedder = comp.embedder
        before = embedder.query_calls
        result = await _add(comp, _note("vecmarkALPHA", "Second"), title="Second", file="2.md")
        assert embedder.query_calls == before
        assert len(_warned(result)) == 1, result

    @pytest.mark.asyncio
    async def test_a_check_that_warns_records_no_access_and_no_query(self, stack):
        """#2683's contract: the check is a read. It ran here (it warned)."""
        comp, _ = stack
        await _add(comp, _note("vecmarkALPHA", "First"), title="First", file="1.md")
        result = await _add(comp, _note("vecmarkALPHA", "Second"), title="Second", file="2.md")
        assert len(_warned(result)) == 1, result
        async with comp.storage._lease_read_db() as db:
            row = db.execute("SELECT COUNT(*) FROM chunks WHERE access_count > 0").fetchone()
        assert row[0] == 0
        assert await comp.storage.get_search_runs() == []


@pytest.mark.asyncio
async def test_a_store_without_vectors_adds_cleanly_with_no_warning(bm25_only_components):
    comp, _ = bm25_only_components
    body = _note("vecmarkALPHA", "Deploys bake five minutes")
    await _add(comp, body, title="First", file="first.md")
    result = await _add(comp, body, title="Second", file="second.md")
    assert result.startswith("Memory added to ")
    assert _warned(result) == []
