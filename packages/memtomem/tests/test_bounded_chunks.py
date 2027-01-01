"""Regressions for exact limits, original source spans and retrieval identity."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from memtomem.chunking import bounded as bounded_module
from memtomem.chunking.bounded import TokenBudget, bound_chunks, chunk_code, chunk_json
from memtomem.chunking.markdown import MarkdownChunker
from memtomem.config import IndexingConfig
from memtomem.indexing.chunk_context import enrich_context
from memtomem.indexing.differ import compute_diff
from memtomem.indexing.engine import IndexEngine
from memtomem.models import Chunk, ChunkMetadata
from memtomem.tools.export_import import _chunk_to_dict, _dict_to_chunk
from memtomem.web.schemas.core import chunk_to_out

pytestmark = pytest.mark.usefixtures("cwd_outside_checkout")


@pytest.fixture
def bounded_config(tmp_path):
    tokenizers = pytest.importorskip("tokenizers")
    alphabet = sorted(tokenizers.pre_tokenizers.ByteLevel.alphabet())
    tokenizer = tokenizers.Tokenizer(
        tokenizers.models.BPE(
            vocab={char: index for index, char in enumerate(alphabet)},
            merges=[],
        )
    )
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.ByteLevel(add_prefix_space=False)
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    return IndexingConfig(
        hard_max_chunk_tokens=64,
        chunk_tokenizer_path=str(path),
        chunk_context_tokens=256,
        chunk_model_tokens=384,
    )


def assert_bounded(chunks, config):
    budget = TokenBudget(config)
    assert chunks
    for chunk in chunks:
        assert budget.count(chunk.content) <= config.hard_max_chunk_tokens
        assert budget.count(chunk.metadata.retrieval_context) <= config.chunk_context_tokens
        assert budget.count(chunk.retrieval_content, special=True) <= config.chunk_model_tokens


@pytest.mark.parametrize(
    "text",
    [
        "긴 한글 문장🙂 e\u0301 " * 100,
        "```python\n" + "x = '" + "a" * 1000 + "'\n```",
        "| long | row |\n|---|---|\n|" + "cells " * 500 + "|",
        "- " + "a single bullet " * 400,
        "\n" * 1000,
    ],
)
def test_lossless_all_text_boundaries(text, bounded_config):
    source = Chunk(
        content=text,
        metadata=ChunkMetadata(
            source_file=Path("note.md"),
            start_line=5,
            heading_hierarchy=("a very long heading " * 100,),
        ),
    )
    chunks = bound_chunks([source], bounded_config)
    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)
    offset = 0
    for chunk in chunks:
        assert chunk.metadata.start_line == 5 + text.count("\n", 0, offset)
        offset += len(chunk.content)


def test_code_keeps_gaps_decorators_comments_and_unicode_names(bounded_config):
    text = (
        "# module context\nimport os\nFLAG = 1\n\n"
        'class 계산기:\n    """Calculate totals."""\n'
        '    @staticmethod\n    def 더하기(값):\n        """Add the input."""\n'
        "        # preserve all statements\n"
        + "        값 += 1\n" * 40
        + "        return 값\n\n# trailing comment\n"
    )
    chunks = chunk_code(Path("math.py"), text, bounded_config)
    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)
    methods = [c for c in chunks if "더하기" in c.metadata.heading_hierarchy]
    assert len(methods) > 1
    assert all(c.metadata.heading_hierarchy == ("math", "계산기", "더하기") for c in methods)
    assert any("Add the input" in c.metadata.retrieval_context for c in methods)
    offset = 0
    for chunk in chunks:
        assert chunk.metadata.start_line == text.count("\n", 0, offset) + 1
        offset += len(chunk.content)
        assert chunk.metadata.end_line == text.count("\n", 0, offset - 1) + 1


def test_parser_failure_still_lossless_and_bounded(bounded_config):
    text = "def broken(:\n" + "문자열" * 300
    chunks = chunk_code(Path("broken.py"), text, bounded_config)
    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)


@pytest.mark.parametrize("suffix", [".js", ".ts", ".tsx", ".jsx"])
def test_js_ts_unicode_and_fallback(suffix, bounded_config):
    text = "// 주석\nclass 계산기 { 더하기(값) {\n" + "값 += 1;\n" * 60 + "return 값; } }\n"
    from memtomem.models import ChunkType

    chunks = chunk_code(Path("module" + suffix), text, bounded_config)
    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)
    symbol_types = {ChunkType.JS_FUNCTION, ChunkType.CODE_CLASS, ChunkType.CODE_FUNCTION}
    if any(c.metadata.chunk_type in symbol_types for c in chunks):
        assert any("더하기" in c.metadata.heading_hierarchy for c in chunks)


def test_json_long_scalar_decoded_with_real_source_span(bounded_config):
    import json

    payload = "첫 줄\nsecond line\n" * 100
    text = json.dumps({"metadata": "example", "a/b~c": payload}, ensure_ascii=False, indent=2)
    chunks = chunk_json(Path("fixture.json"), text, bounded_config)
    values = [c for c in chunks if c.metadata.heading_hierarchy[-1] == "/a~1b~0c"]
    assert "".join(c.content for c in values) == payload
    assert all(c.metadata.start_line == c.metadata.end_line == 3 for c in values)
    assert_bounded(chunks, bounded_config)


def test_json_array_and_invalid_input(bounded_config):
    import json

    text = json.dumps(["word " * 40, {"next": "한글 " * 40}])
    chunks = chunk_json(Path("records.json"), text, bounded_config)
    assert any(c.metadata.heading_hierarchy[-1] == "/1/next" for c in chunks)
    assert_bounded(chunks, bounded_config)
    invalid = '{ "a": ' + "broken" * 100
    fallback = chunk_json(Path("invalid.json"), invalid, bounded_config)
    assert "".join(c.content for c in fallback) == invalid
    assert_bounded(fallback, bounded_config)


def test_json_scalar_siblings_pack_with_parent_range_and_floor(bounded_config):
    import json

    config = bounded_config.model_copy(update={"min_chunk_tokens": 24, "target_chunk_tokens": 42})
    text = json.dumps({"floors": {f"k{index:02}": 0.5 for index in range(40)}}, indent=2)
    chunks = chunk_json(Path("floors.json"), text, config)
    budget = TokenBudget(config)

    assert len(chunks) < 20
    assert all(budget.count(chunk.content) >= config.min_chunk_tokens for chunk in chunks)
    assert all(chunk.metadata.retrieval_context.startswith("JSON members: {") for chunk in chunks)
    assert all(
        json.loads(chunk.metadata.heading_hierarchy[-1])["parent"] == "/floors" for chunk in chunks
    )
    assert all('"k' in chunk.content and "0.5" in chunk.content for chunk in chunks)
    assert all(
        chunk.metadata.source_read_only and chunk.metadata.source_span_hash is None
        for chunk in chunks
    )
    assert_bounded(chunks, config)

    # The engine bypasses its generic short-chunk merge for bounded JSON.
    indexed = IndexEngine(None, None, config).chunk_content(Path("floors.json"), text)
    assert [chunk.content for chunk in indexed] == [chunk.content for chunk in chunks]


def test_json_array_groups_preserve_source_slices_and_line_ranges(bounded_config):
    import json

    config = bounded_config.model_copy(update={"min_chunk_tokens": 24, "target_chunk_tokens": 42})
    text = (
        '{"records":[\n'
        + ",\n".join(json.dumps({"id": index, "score": 0.5}) for index in range(30))
        + "\n]}"
    )
    chunks = chunk_json(Path("records.json"), text, config)

    assert len(chunks) < 30
    assert any(
        chunk.metadata.retrieval_context.startswith("JSON members: {")
        and json.loads(chunk.metadata.heading_hierarchy[-1])["parent"] == "/records"
        for chunk in chunks
    )
    for chunk in chunks:
        start = text.index(chunk.content)
        end = start + len(chunk.content)
        assert chunk.metadata.start_line == text.count("\n", 0, start) + 1
        assert chunk.metadata.end_line == text.count("\n", 0, end) + 1
    assert_bounded(chunks, config)


def test_json_short_tail_borrows_member_from_left(monkeypatch):
    class CharBudget:
        @staticmethod
        def count(value):
            return len(value)

    members = [
        bounded_module._JsonMember(0, 0, 25, "a", 25),
        bounded_module._JsonMember(25, 25, 35, "b", 10),
        bounded_module._JsonMember(35, 35, 50, "c", 15),
    ]
    monkeypatch.setattr(
        bounded_module,
        "_json_member_anchor",
        lambda member, size, floor, target: member.segment == "b",
    )
    assert bounded_module._pack_json_siblings(
        "A" * 25 + "B" * 10 + "C" * 15,
        members,
        CharBudget(),
        floor=20,
        target=30,
        ceiling=40,
    ) == [(0, 1), (1, 3)]


def test_json_front_key_insert_preserves_later_chunk_identity(bounded_config):
    import json

    config = bounded_config.model_copy(
        update={"hard_max_chunk_tokens": 512, "chunk_model_tokens": 1024}
    )
    values = {f"k{index:06}": index for index in range(2000)}
    before = chunk_json(Path("values.json"), json.dumps(values, indent=2), config)
    after = chunk_json(Path("values.json"), json.dumps({"k000000a": 1, **values}, indent=2), config)
    old_identity = {(chunk.content, chunk.metadata.retrieval_context) for chunk in before}

    assert len(before) < 200
    assert (
        sum(
            (chunk.content, chunk.metadata.retrieval_context) not in old_identity for chunk in after
        )
        <= len(after) // 8
    )
    assert_bounded(after, config)


def test_json_group_range_displays_raw_member_names_and_parent_pointer(bounded_config):
    import json

    config = bounded_config.model_copy(update={"min_chunk_tokens": 20, "target_chunk_tokens": 0})
    text = json.dumps({"p/a~b": {"~1": 0.5, "a/b~c": 0.5, "barrier": "x" * 100}})
    chunks = chunk_json(Path("special.json"), text, config)
    grouped = [
        chunk for chunk in chunks if chunk.metadata.retrieval_context.startswith("JSON members:")
    ]

    assert len(grouped) == 1
    assert json.loads(grouped[0].metadata.heading_hierarchy[-1]) == {
        "parent": "/p~1a~0b",
        "first": "~1",
        "last": "a/b~c",
    }
    assert bounded_module._JsonMember(0, 0, 0, "~1", 0).segment == "~01"
    assert_bounded(chunks, config)


def test_json_small_document_and_unavoidable_short_member(bounded_config):
    import json

    config = bounded_config.model_copy(update={"min_chunk_tokens": 24, "target_chunk_tokens": 42})
    small = '{"score": 0.5}'
    one = chunk_json(Path("small.json"), small, config)
    assert len(one) == 1
    assert one[0].content == small

    # The long string consumes its own budget; its tiny sibling has no legal
    # same-parent group and keeps its exact pointer.
    text = json.dumps({"large": "x" * 100, "score": 0.5})
    chunks = chunk_json(Path("mixed.json"), text, config)
    short = [chunk for chunk in chunks if chunk.content == "0.5"]
    assert len(short) == 1
    assert short[0].metadata.retrieval_context.startswith("JSON pointer: /score")
    assert_bounded(chunks, config)


def test_engine_final_budget_after_overlap(bounded_config):
    config = bounded_config.model_copy(update={"chunk_overlap_tokens": 20})
    engine = IndexEngine(None, None, config)
    chunks = engine.chunk_content(Path("note.md"), "# Title\n\n" + "a " * 3000)
    assert_bounded(chunks, config)


def test_context_change_reembeds_but_preserves_body_id():
    old = Chunk(
        content="return total",
        metadata=ChunkMetadata(
            source_file=Path("code.py"),
            retrieval_context="old purpose",
        ),
    )
    new = Chunk(
        content=old.content, metadata=replace(old.metadata, retrieval_context="new purpose")
    )
    state = {str(old.id): (old.content_hash, (), (), None, None, "old purpose")}
    diff = compute_diff(state, [new])
    assert diff.to_upsert == [new]
    assert new.id == old.id and new.content_hash == old.content_hash
    assert not diff.to_delete and not diff.metadata_only


@pytest.mark.asyncio
async def test_storage_export_api_and_rebuild_preserve_context(storage):
    original = Chunk(
        content="plain body",
        metadata=ChunkMetadata(
            source_file=Path("/tmp/description.md"),
            retrieval_context="contextuniqueterm",
        ),
    )
    await storage.upsert_chunks([original])
    stored = (await storage.get_chunks_batch([original.id]))[original.id]
    assert stored.retrieval_content == original.retrieval_content
    assert chunk_to_out(stored).retrieval_context == "contextuniqueterm"
    imported, _ = _dict_to_chunk(_chunk_to_dict(stored))
    assert imported.retrieval_content == stored.retrieval_content
    before = await storage.bm25_search("contextuniqueterm", 10)
    assert before
    await storage.rebuild_fts()
    assert await storage.bm25_search("contextuniqueterm", 10)
    stored.metadata = replace(stored.metadata, retrieval_context="replacementterm")
    await storage.upsert_chunks([stored])
    assert not await storage.bm25_search("contextuniqueterm", 10)
    assert await storage.bm25_search("replacementterm", 10)


@pytest.mark.asyncio
async def test_optional_llm_cache_dependency_and_failure(bounded_config, storage):
    class LLM:
        generate = AsyncMock(return_value="Adds the input.")

    llm = LLM()
    chunks = chunk_code(Path("code.py"), "def add(x):\n    return x + 1\n", bounded_config)
    await enrich_context(chunks, bounded_config, llm, storage)
    llm.generate.assert_not_called()
    await storage.upsert_chunks(chunks)
    config = bounded_config.model_copy(update={"enrich_chunk_context": True})
    await enrich_context(chunks, config, llm, storage)
    calls = llm.generate.call_count
    fresh = chunk_code(Path("code.py"), "def add(x):\n    return x + 1\n", config)
    await enrich_context(fresh, config, llm, storage)
    assert llm.generate.call_count == calls
    assert fresh[0].retrieval_content == chunks[0].retrieval_content
    changed = chunk_code(Path("code.py"), "def add(x):\n    return x + 2\n", config)
    structural = changed[0].metadata.retrieval_context
    llm.generate.side_effect = TimeoutError
    await enrich_context(changed, config, llm, storage)
    assert llm.generate.call_count > calls
    assert changed[0].metadata.retrieval_context == structural


@pytest.mark.asyncio
async def test_storage_rejects_entire_oversized_batch(storage, bounded_config):
    """A refusal here is a ``StorageError``, the error every caller maps.

    A bare ``ValueError`` escaped the whole call chain — auto-tag, dedup and
    the consolidation engine all re-upsert chunks and none of them catch one —
    and inside ``storage.transaction()`` it aborted the surrounding group.
    """
    from memtomem.errors import StorageError

    storage._chunk_budget_config = bounded_config
    good = Chunk(content="good", metadata=ChunkMetadata(source_file=Path("good.md")))
    bad = Chunk(content="x" * 1000, metadata=ChunkMetadata(source_file=Path("bad.md")))
    with pytest.raises(StorageError, match="body exceeds") as raised:
        await storage.upsert_chunks([good, bad])
    # The refused chunk is named, not buried under "transaction rolled back".
    assert str(bad.id) in str(raised.value)
    assert await storage.get_chunk(good.id) is None
    assert await storage.get_chunk(bad.id) is None


@pytest.mark.asyncio
async def test_a_body_already_stored_can_still_be_written_back(storage, bounded_config):
    """Turning a budget on over an existing DB leaves oversized rows behind.

    That is the documented migration (``mm index --force`` converts them), so a
    caller changing only tags or a namespace has to be able to write such a row
    back. Validating every body on every upsert made those rows permanently
    unwritable, and auto-tag, dedup and consolidation all rebuild a Chunk from
    the stored content before re-upserting it.
    """
    from dataclasses import replace as replace_meta

    legacy = Chunk(content="x" * 1000, metadata=ChunkMetadata(source_file=Path("legacy.md")))
    await storage.upsert_chunks([legacy])  # no budget configured yet
    assert await storage.get_chunk(legacy.id) is not None

    storage._chunk_budget_config = bounded_config
    retagged = Chunk(
        id=legacy.id,
        content=legacy.content,
        metadata=replace_meta(legacy.metadata, tags=("added",)),
    )
    await storage.upsert_chunks([retagged])

    stored = await storage.get_chunk(legacy.id)
    assert stored is not None
    assert stored.metadata.tags == ("added",)

    # A *new* oversized body for that same id is still refused.
    from memtomem.errors import StorageError

    grown = Chunk(
        id=legacy.id,
        content="y" * 1200,
        metadata=legacy.metadata,
    )
    with pytest.raises(StorageError, match="body exceeds"):
        await storage.upsert_chunks([grown])


@pytest.mark.asyncio
async def test_grandfathering_compares_bodies_not_hashes(storage, bounded_config):
    """A matching ``content_hash`` does not mean a matching body.

    ``Chunk.content_hash`` is taken over NFC-normalised text, so a precomposed
    string and its decomposed twin hash identically while differing in length
    and in token count. Keying the exemption on the hash let a caller replace a
    grandfathered row with a *different, larger* body under an active ceiling —
    an honest recomputed hash, no tampering required.
    """
    from memtomem.errors import StorageError

    budget = TokenBudget(bounded_config)
    precomposed = "\u00e9" * 30  # é
    decomposed = "e\u0301" * 30  # e + combining acute
    assert precomposed != decomposed
    legacy = Chunk(content=precomposed, metadata=ChunkMetadata(source_file=Path("nfc.md")))
    swapped = Chunk(id=legacy.id, content=decomposed, metadata=legacy.metadata)
    assert legacy.content_hash == swapped.content_hash
    assert budget.count(legacy.content) < budget.count(swapped.content)

    await storage.upsert_chunks([legacy])
    storage._chunk_budget_config = bounded_config

    with pytest.raises(StorageError, match="body exceeds"):
        await storage.upsert_chunks([swapped])
    stored = await storage.get_chunk(legacy.id)
    assert stored is not None
    assert stored.content == precomposed


@pytest.mark.asyncio
async def test_only_a_body_that_cannot_pass_is_grandfathered(storage, bounded_config):
    """ "Unchanged" is not the test; "could never pass" is.

    A row written under the current budget also has an unchanged body on a
    tag-only rewrite. Waiving its composed-input check would let a caller push
    a valid row past the model ceiling by growing only its description, which is
    the opposite of what the exemption is for. So the fitting body gets the full
    check and only the oversized one is exempt.

    Asserted on the decision rather than on an overflow, because the config
    validator reserves headroom precisely to keep an overflow off the ordinary
    path — a test that waited for one would pin nothing.
    """
    from memtomem.chunking import bounded as bounded_module

    calls: list[tuple[str, str]] = []
    real_validate = bounded_module.TokenBudget.validate
    real_description = bounded_module.TokenBudget.validate_description

    def spy_validate(self, chunk):
        calls.append(("validate", chunk.content))
        return real_validate(self, chunk)

    def spy_description(self, chunk):
        calls.append(("validate_description", chunk.content))
        return real_description(self, chunk)

    fits = Chunk(content="x" * 10, metadata=ChunkMetadata(source_file=Path("fits.md")))
    oversized = Chunk(content="y" * 1000, metadata=ChunkMetadata(source_file=Path("big.md")))
    await storage.upsert_chunks([fits, oversized])
    storage._chunk_budget_config = bounded_config

    budget = TokenBudget(bounded_config)
    assert budget.count(fits.content) <= budget.body
    assert budget.count(oversized.content) > budget.body

    bounded_module.TokenBudget.validate = spy_validate
    bounded_module.TokenBudget.validate_description = spy_description
    try:
        await storage.upsert_chunks([fits, oversized])
    finally:
        bounded_module.TokenBudget.validate = real_validate
        bounded_module.TokenBudget.validate_description = real_description

    # ``validate`` delegates to ``validate_description``, so the fitting body
    # legitimately shows both; what distinguishes the two paths is whether the
    # full check ran at all.
    assert ("validate", fits.content) in calls, "a body that fits is fully checked"
    assert ("validate", oversized.content) not in calls, "the oversized body stays exempt"
    assert ("validate_description", oversized.content) in calls, (
        "and its description is still bounded"
    )


@pytest.mark.asyncio
async def test_a_grandfathered_body_cannot_be_grown_past_the_model_ceiling(storage, bounded_config):
    """The body exemption waives the per-chunk ceiling, never the model one.

    A body over the per-chunk limit can still compose well under the model
    limit, so exempting it there would let a caller push the row past the limit
    the budget exists to enforce by growing only its description — and the
    embedder would silently truncate its input. The escape hatch is a body that
    on its own exceeds the model budget: no description makes that fit, so
    demanding it would make the row unwritable, which is the failure the
    exemption is for.
    """
    from memtomem.errors import StorageError

    budget = TokenBudget(bounded_config)
    body = "z" * 127
    assert budget.count(body) > budget.body, "the fixture body must be grandfathered"

    legacy = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("legacy.md")))
    await storage.upsert_chunks([legacy])
    storage._chunk_budget_config = bounded_config

    grown = Chunk(
        id=legacy.id,
        content=body,
        metadata=replace(
            legacy.metadata, retrieval_context="d" * bounded_config.chunk_context_tokens
        ),
    )
    # The description fits the context budget on its own; only the composition
    # overflows, which is the case the old condition let through.
    budget.validate_description(grown)
    assert budget.count(grown.retrieval_content, special=True) > budget.model

    with pytest.raises(StorageError, match="composed retrieval input exceeds"):
        await storage.upsert_chunks([grown])

    # The same row with a description that composes inside the budget is fine.
    modest = Chunk(
        id=legacy.id,
        content=body,
        metadata=replace(legacy.metadata, retrieval_context="short"),
    )
    await storage.upsert_chunks([modest])
    stored = await storage.get_chunk(legacy.id)
    assert stored is not None
    assert stored.metadata.retrieval_context == "short"


@pytest.mark.asyncio
async def test_a_body_larger_than_the_model_budget_stays_writable(storage, bounded_config):
    """The escape hatch: no description can make this body fit, so do not ask."""
    budget = TokenBudget(bounded_config)
    body = "z" * 800
    assert budget.count(body) > budget.model

    legacy = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("huge.md")))
    await storage.upsert_chunks([legacy])
    storage._chunk_budget_config = bounded_config

    retagged = Chunk(
        id=legacy.id,
        content=body,
        metadata=replace(legacy.metadata, tags=("added",)),
    )
    await storage.upsert_chunks([retagged])
    stored = await storage.get_chunk(legacy.id)
    assert stored is not None
    assert stored.metadata.tags == ("added",)


@pytest.mark.asyncio
async def test_a_grandfathered_body_does_not_grandfather_a_new_description(storage, bounded_config):
    """The exemption is per component.

    An unchanged body waives the body and composed-input checks, because both
    are functions of that same body and would refuse it whatever the caller
    does. The description is text the caller chose on *this* write, so it stays
    bounded — otherwise a legacy row became a hole for an unbounded one.
    """
    from dataclasses import replace as replace_meta

    from memtomem.errors import StorageError

    legacy = Chunk(content="x" * 1000, metadata=ChunkMetadata(source_file=Path("legacy.md")))
    await storage.upsert_chunks([legacy])
    storage._chunk_budget_config = bounded_config

    oversized_description = Chunk(
        id=legacy.id,
        content=legacy.content,
        metadata=replace_meta(legacy.metadata, retrieval_context="d" * 4000),
    )
    with pytest.raises(StorageError, match="description exceeds"):
        await storage.upsert_chunks([oversized_description])

    # A description that fits is still accepted on the same grandfathered body.
    ok = Chunk(
        id=legacy.id,
        content=legacy.content,
        metadata=replace_meta(legacy.metadata, retrieval_context="short description"),
    )
    await storage.upsert_chunks([ok])
    stored = await storage.get_chunk(legacy.id)
    assert stored is not None
    assert stored.metadata.retrieval_context == "short description"


@pytest.mark.asyncio
async def test_embedding_failure_keeps_existing_file(components, bounded_config, tmp_path):
    config = bounded_config.model_copy(update={"memory_dirs": [tmp_path]})
    source = tmp_path / "safe.py"
    source.write_text('def add(x):\n    """Adds an input."""\n    return x + 1\n')
    embedder = AsyncMock()
    embedder.dimension = 1024
    embedder.embed_texts = AsyncMock(
        side_effect=lambda texts, **kwargs: [[0.1] * 1024 for _ in texts]
    )
    engine = IndexEngine(components.storage, embedder, config)
    await engine.index_file(source)
    original = await components.storage.get_chunk_index_state(source)
    assert original
    source.write_text('def add(x):\n    """Updated purpose."""\n' + "    x += 1\n" * 100)
    embedder.embed_texts.side_effect = RuntimeError("embedding unavailable")
    result = await engine.index_file(source, force=True)
    assert result.errors
    assert await components.storage.get_chunk_index_state(source) == original


@pytest.mark.asyncio
async def test_import_rejects_oversized_bundle_before_embedding(storage, bounded_config, tmp_path):
    from memtomem.tools.export_import import ExportBundle, import_chunks

    good = Chunk(content="small", metadata=ChunkMetadata(source_file=Path("good.md")))
    bad = Chunk(content="x" * 1000, metadata=ChunkMetadata(source_file=Path("large.md")))
    bundle = tmp_path / "bundle.json"
    bundle.write_text(
        ExportBundle(total_chunks=2, chunks=[_chunk_to_dict(good), _chunk_to_dict(bad)]).to_json()
    )
    embedder = AsyncMock()
    with pytest.raises(ValueError, match="No records imported"):
        await import_chunks(storage, embedder, bundle, indexing_config=bounded_config)
    embedder.embed_texts.assert_not_called()
    assert await storage.get_chunk(good.id) is None


@pytest.mark.asyncio
async def test_runtime_rejects_incompatible_onnx_truncation(bounded_config):
    from memtomem.config import EmbeddingConfig, Mem2MemConfig
    from memtomem.runtime.components import create_components

    config = Mem2MemConfig(
        indexing=bounded_config,
        embedding=EmbeddingConfig(
            provider="onnx",
            model="bge-m3",
            max_sequence_tokens=128,
        ),
    )
    with pytest.raises(ValueError, match="exceeds ONNX max_sequence_tokens"):
        await create_components(config, load_ambient_config=False)


def test_duplicate_json_keys_are_lossless(bounded_config):
    text = '{"same":"' + "apple " * 100 + '","same":"SECOND_RECORD"}'
    chunks = chunk_json(Path("duplicate.json"), text, bounded_config)
    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)


def test_a_line_break_the_table_does_not_know_degrades_instead_of_failing(bounded_config):
    """``ast`` counts lines by universal-newline rules; the table counts ``\n``.

    A lone ``\r`` therefore gives ``ast`` more lines than the table has. The
    indexer reads with universal newlines so this cannot arrive through it, but
    a direct caller holding raw bytes can still get here, and losing the whole
    file to an ``IndexError`` over a parser detail is the wrong failure. Semantic
    boundaries are optional; the lossless partition and the token ceiling are not.
    """
    text = "def a():\r    return 1\r\rdef b():\r    return 2\r"
    assert "\n" not in text, "the fixture is only interesting without any \\n"

    chunks = chunk_code(Path("cr.py"), text, bounded_config)

    assert "".join(c.content for c in chunks) == text
    assert_bounded(chunks, bounded_config)


def test_packed_code_chunks_carry_the_final_line_range(bounded_config):
    """Packing merges trailing whitespace into the previous chunk.

    The merged chunk's ``end_line`` has to move with it, or the range a search
    reads points at the wrong lines. The range lives in the columns rather than
    in ``retrieval_context`` — putting it in the description made every chunk
    below an edit re-embed — so this reads the columns.
    """
    text = "def one():\n    return 1\n\n\ndef two():\n    return 2\n"
    chunks = chunk_code(Path("spans.py"), text, bounded_config)
    assert "".join(c.content for c in chunks) == text
    lines = text.count("\n")
    for chunk in chunks:
        meta = chunk.metadata
        assert 1 <= meta.start_line <= meta.end_line <= lines
        assert meta.retrieval_context
        # Position-independent: nothing in the description names a line.
        assert "Lines:" not in meta.retrieval_context
    # Contiguous cover: each chunk starts where the previous one ended.
    assert chunks[0].metadata.start_line == 1
    assert chunks[-1].metadata.end_line == lines


def _assert_fragments_sit_on_their_lines(chunks, text):
    """Every source line a fragment carries lies inside the fragment's range."""
    source = text.split("\n")
    previous = 1
    for chunk in chunks:
        meta = chunk.metadata
        assert 1 <= meta.start_line <= meta.end_line <= len(text.splitlines())
        own = chunk.content[meta.overlap_before : len(chunk.content) - meta.overlap_after]
        # A fragment of borrowed overlap alone sits where its text does.
        if own.strip():
            assert meta.start_line >= previous
            previous = meta.start_line
            # Exact where the first own line names one place in the file.
            # Headings are skipped: merging repeats them inside the body.
            first = next(line for line in own.split("\n") if line)
            if source.count(first) == 1 and not first.startswith("#"):
                assert meta.start_line == source.index(first) + 1, (meta.start_line, first)
        window = source[meta.start_line - 1 : meta.end_line]
        for line in own.split("\n"):
            # Merge labels and lines cut mid-way are not source lines.
            if line and line in source:
                assert line in window, (meta.start_line, meta.end_line, line)


def test_merged_yaml_fragments_carry_their_own_lines(bounded_config):
    """Merging writes each key's label above its block, lines the file lacks.

    Counting the merged body's newlines placed fragments two lines lower per
    merged key, overlapping the next fragment and running past the end of
    the file.
    """
    text = "# definitions\n\n" + "\n".join(
        f"key_{k}:\n"
        + "".join(f'  field_{f}: "value {k}.{f} with enough words to fill"\n' for f in range(7))
        for k in range(6)
    )
    chunks = IndexEngine(None, None, bounded_config).chunk_content(Path("defs.yaml"), text)
    assert any(c.content.split("\n")[0] == "key_0" for c in chunks), "the fixture must merge"
    assert len(chunks) > 6, "the fixture must split"
    _assert_fragments_sit_on_their_lines(chunks, text)


def test_a_multiline_key_label_keeps_later_lines_in_place(bounded_config):
    """A decoded YAML key can hold a newline, so its restored label spans lines."""
    config = bounded_config.model_copy(update={"max_chunk_tokens": 2000})
    text = '"a\\nb": hello\nnormal:\n' + "".join(
        f"  field_{i}: value{i} abcdefghijklmnop\n" for i in range(8)
    )
    chunks = IndexEngine(None, None, config).chunk_content(Path("keys.yaml"), text)
    assert chunks[0].content.startswith("a\nb\n\n"), "the fixture must restore a multiline label"
    _assert_fragments_sit_on_their_lines(chunks, text)


@pytest.mark.parametrize("overlap", [20, 4], ids=["whole-fragments", "mixed-fragments"])
def test_overlapped_markdown_fragments_carry_their_own_lines(bounded_config, overlap):
    config = bounded_config.model_copy(update={"chunk_overlap_tokens": overlap})
    text = "".join(
        f"# Part {p}\n\n" + "".join(f"part {p} line {i} says something\n" for i in range(12)) + "\n"
        for p in range(3)
    )
    chunks = IndexEngine(None, None, config).chunk_content(Path("note.md"), text)
    assert any(c.metadata.overlap_before for c in chunks), "the fixture must overlap"
    _assert_fragments_sit_on_their_lines(chunks, text)


_RST_BODY = "".join(f"body line {i:02d} with some words\n" for i in range(20))


@pytest.mark.parametrize(
    "text",
    [
        "Title\n=====\n\n" + _RST_BODY,
        "=====\nTitle\n=====\n\n" + _RST_BODY,
        "Intro.\n\n=====\nTitle\n=====\n\n" + _RST_BODY + "\nNext\n----\n\n" + _RST_BODY,
    ],
    ids=["underline", "overline", "overline-after-preamble"],
)
def test_split_rst_sections_keep_their_lines(bounded_config, text):
    """The RST chunker drops a heading's adornment lines from the body.

    Read as its span line for line, the body put every fragment after the
    first one line early per dropped adornment line.
    """
    config = bounded_config.model_copy(update={"min_chunk_tokens": 0, "max_chunk_tokens": 2000})
    chunks = IndexEngine(None, None, config).chunk_content(Path("doc.rst"), text)
    assert len(chunks) > 2, "the fixture must split"
    assert not any("=====" in c.content for c in chunks)
    _assert_fragments_sit_on_their_lines(chunks, text)


@pytest.mark.parametrize(
    "text",
    [
        "# A\n\n" + "unique body a\n" * 20 + "\n# B\n\n" + "repeat b\n" * 30,
        "# A\n\n" + "a\n" * 40 + "\n# B\n\n" + "b\n" * 40,
    ],
    ids=["edge-of-parent", "copy-of-neighbour"],
)
def test_identical_overlapped_fragments_keep_distinct_storage_keys(bounded_config, text):
    """Storage keys rows on ``(content_hash, start_line)`` and ignores repeats.

    Placing borrowed overlap at its parent's edge gave identical fragments one
    start line, so inserts dropped them and a line-range refresh of an existing
    index failed on the unique index. Placing it where its text sits instead
    makes it a byte-for-byte copy of the neighbour's own fragment there.
    """
    config = bounded_config.model_copy(
        update={"min_chunk_tokens": 0, "max_chunk_tokens": 2000, "chunk_overlap_tokens": 30}
    )
    chunks = IndexEngine(None, None, config).chunk_content(Path("note.md"), text)
    keys = [(c.content_hash, c.metadata.start_line) for c in chunks]
    assert len(set(keys)) == len(keys)
    _assert_fragments_sit_on_their_lines(chunks, text)


def test_identical_label_fragments_keep_distinct_storage_keys(bounded_config):
    """A merge label long enough to split yields fragments holding no source line.

    Each takes the nearest source line, so identical ones shared a storage key.
    """
    config = bounded_config.model_copy(update={"min_chunk_tokens": 1000, "max_chunk_tokens": 2000})
    key = "\\n".join(["repeat"] * 40)
    text = f'"{key}": hello\nnormal:\n' + "".join(f"  field_{i}: value{i}\n" for i in range(8))
    chunks = IndexEngine(None, None, config).chunk_content(Path("keys.yaml"), text)
    assert chunks[0].content.startswith("repeat\nrepeat"), "the fixture must split a label"
    keys = [(c.content_hash, c.metadata.start_line) for c in chunks]
    assert len(set(keys)) == len(keys)
    _assert_fragments_sit_on_their_lines(chunks, text)


@pytest.mark.parametrize("overlap", [10, 20, 30])
def test_sections_split_with_overlap_keep_their_lines(bounded_config, overlap):
    """The Markdown chunker's own overlap carries text from real lines too.

    Recording it as lines the file lacks placed a fragment of it at the next
    line of the body, outside every line it shows.
    """
    config = bounded_config.model_copy(
        update={"min_chunk_tokens": 0, "max_chunk_tokens": 60, "chunk_overlap_tokens": overlap}
    )
    text = "# A\n\n" + "".join(f"line {i:03d} abcdefghijklmnop\n" for i in range(60))
    source = text.split("\n")
    chunks = IndexEngine(None, None, config).chunk_content(Path("a.md"), text)
    for chunk in chunks:
        meta = chunk.metadata
        assert 1 <= meta.start_line <= meta.end_line <= len(text.splitlines())
        shown = [source.index(line) + 1 for line in chunk.content.split("\n") if line in source]
        if shown:
            assert any(meta.start_line <= n <= meta.end_line for n in shown), meta


@pytest.mark.parametrize(
    "body",
    ["repeat\n" * 198, "".join(f"see [[page|alias {i}]] item\n" for i in range(40))],
    ids=["repeated-lines", "rewritten-lines"],
)
@pytest.mark.parametrize("section_max", [2000, 100], ids=["whole-section", "split-section"])
def test_a_section_body_starts_below_its_heading(bounded_config, body, section_max):
    """No line of the body has to match the file for the range to be right."""
    config = bounded_config.model_copy(
        update={"min_chunk_tokens": 0, "max_chunk_tokens": section_max}
    )
    text = "# T\n\n" + body
    chunks = IndexEngine(None, None, config).chunk_content(Path("t.md"), text)
    assert len(chunks) > 1, "the fixture must split"
    assert chunks[0].metadata.start_line == 3
    assert chunks[-1].metadata.end_line == len(text.splitlines())


def test_rewritten_markdown_lines_keep_exact_fragment_ranges(bounded_config):
    """Wikilink resolution rewrites a line without moving it; ranges stay exact."""
    lines = ["# Notes", ""] + [
        f"L{n} see [[page|alias]] for detail" if n % 3 else f"L{n} plain detail line here"
        for n in range(3, 63)
    ]
    text = "\n".join(lines) + "\n"
    chunks = IndexEngine(None, None, bounded_config).chunk_content(Path("notes.md"), text)
    assert len(chunks) > 3, "the fixture must split"
    for chunk in chunks:
        meta = chunk.metadata
        body = chunk.content.rstrip("\n").split("\n")
        first, last = body[0], body[-1]
        if first.startswith("L"):
            assert meta.start_line == int(first.split()[0][1:])
        if last.startswith("L") and chunk.content.endswith("\n"):
            assert meta.end_line == int(last.split()[0][1:])


def _section_spans(text):
    chunks = MarkdownChunker().chunk_file(Path("w.md"), text)
    return [
        (c.metadata.heading_hierarchy, c.metadata.start_line, c.metadata.end_line, c.line_map)
        for c in chunks
    ]


def test_a_wikilink_across_lines_moves_no_later_line():
    """Resolving an aliased link drops its target; a newline in it would go too (#2696)."""
    text = "# A\n\nsee [[tar\nget|alias]] here\nA2\n\n# B\n\nB1\nB2\n"
    assert _section_spans(text) == [
        (("# A",), 1, 6, (3, 4, 5)),
        (("# B",), 7, 10, (9, 10)),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "# A\n\nsee [[tar\nget|alias]]# Fake\nbody\n\n# B\n\nB1\n",
            [(("# A",), 1, 6, (3, 4, 5)), (("# B",), 7, 9, (9,))],
        ),
        (
            "# A\n\nsee [[tar\nget|alias]]```\n# B\nbody\n",
            [(("# A",), 1, 4, (3, 4)), (("# B",), 5, 6, (6,))],
        ),
        (
            "# A\n\n> created: [[tar\nget|alias]]tags: [fake]\n\nbody\n",
            [(("# A",), 1, 6, (3, 4, 5, 6))],
        ),
    ],
    ids=["heading-after-link", "fence-after-link", "tags-after-link"],
)
def test_text_after_a_wikilink_across_lines_stays_on_its_line(text, expected):
    """Padding the dropped newline back would start a line with the text after ``]]``."""
    assert _section_spans(text) == expected
    tags = [c.metadata.tags for c in MarkdownChunker().chunk_file(Path("w.md"), text)]
    assert tags == [()] * len(expected)


def test_only_one_line_wikilinks_resolve():
    text = "# N\n\nx [[a|b]] y [[c]]\n[[d\ne]] [[f|g\nh]]\n"
    (chunk,) = MarkdownChunker().chunk_file(Path("w.md"), text)
    assert chunk.content == "x b y c\n[[d\ne]] [[f|g\nh]]"


def test_fragments_after_a_wikilink_across_lines_keep_their_lines(bounded_config):
    config = bounded_config.model_copy(update={"min_chunk_tokens": 0, "max_chunk_tokens": 2000})
    text = "# T\n\nsee [[tar\nget|alias]] here\n" + "".join(
        f"line {i:02d} with some more words\n" for i in range(20)
    )
    chunks = IndexEngine(None, None, config).chunk_content(Path("w.md"), text)
    assert len(chunks) > 1, "the fixture must split"
    checked = 0
    for chunk in chunks:
        first = chunk.content.split("\n", 1)[0]
        if first.startswith("line "):
            assert chunk.metadata.start_line == 5 + int(first.split()[1])
            checked += 1
    assert checked, "no fragment starts on a labelled line"


def test_long_input_never_tokenizes_an_unbounded_remainder(bounded_config, monkeypatch):
    budget = TokenBudget(bounded_config)
    observed = []
    original = budget.count

    def count(text, **kwargs):
        observed.append(len(text))
        return original(text, **kwargs)

    monkeypatch.setattr(budget, "count", count)
    text = "a" * 317_228
    spans = budget.spans(text)
    assert "".join(text[a:b] for a, b in spans) == text
    assert max(observed) <= 65_536


@pytest.mark.asyncio
async def test_description_cache_has_source_lifecycle(storage):
    path = Path("cache.py")
    await storage.set_chunk_descriptions(path, {"orphan": "must not persist"})
    assert await storage.get_chunk_descriptions(path) == {}
    chunk = Chunk(content="safe", metadata=ChunkMetadata(source_file=path))
    await storage.upsert_chunks([chunk])
    await storage.set_chunk_descriptions(path, {"old": "old description"})
    await storage.set_chunk_descriptions(path, {"new": "new description"})
    assert await storage.get_chunk_descriptions(path) == {"new": "new description"}
    await storage.delete_by_source(path)
    assert await storage.get_chunk_descriptions(path) == {}


def test_budget_changes_require_restart(bounded_config):
    from memtomem.config import Mem2MemConfig
    from memtomem.chunking.bounded import validate_budget_configuration

    old = Mem2MemConfig(indexing=bounded_config)
    new = old.model_copy(deep=True)
    new.indexing.chunk_context_tokens += 1
    with pytest.raises(ValueError, match="restart"):
        validate_budget_configuration(new, old)


@pytest.mark.asyncio
async def test_crlf_code_is_partitioned_losslessly_and_never_rewritten(
    storage, bounded_config, tmp_path
):
    """Chunks reassemble the file *as the indexer read it*, and the file is untouched.

    The indexer reads with universal newlines, which is what every downstream
    reader is specified over: ``chunking/markdown._FRONT_MATTER_RE`` and
    ``indexing/redaction_exemption`` both stop matching on ``\r``, so a
    byte-preserving read silently drops a CRLF note's tags, validity window and
    ``redaction:`` declaration. Losslessness is therefore a property of the
    decoded text — no character dropped between chunks — not of the raw bytes.
    """
    path = tmp_path / "crlf.py"
    source = b"def f():\r\n    return 1\r\n\r\n"
    path.write_bytes(source)
    embedder = AsyncMock()
    embedder.dimension = 0
    embedder.model_name = "none"
    config = bounded_config.model_copy(update={"memory_dirs": [tmp_path]})
    engine = IndexEngine(storage, embedder, config)
    await engine.index_file(path)
    chunks = await storage.list_chunks_by_source(path, limit=None)
    assert "".join(c.content for c in chunks) == path.read_text(encoding="utf-8")
    # The source file is never rewritten, whatever the indexer decoded.
    assert path.read_bytes() == source


@pytest.mark.asyncio
async def test_crlf_frontmatter_still_declares_and_still_tags(storage, bounded_config, tmp_path):
    """The regression a byte-preserving read caused, pinned end to end."""
    from memtomem.indexing.redaction_exemption import declared_exemption

    path = tmp_path / "note.md"
    body = "---\nvalid_from: 2024-01-01\ntags: [alpha]\n---\n# Title\n\nSome body text.\n"
    path.write_bytes(body.replace("\n", "\r\n").encode())
    embedder = AsyncMock()
    embedder.dimension = 0
    embedder.model_name = "none"
    config = bounded_config.model_copy(update={"memory_dirs": [tmp_path]})
    engine = IndexEngine(storage, embedder, config)
    await engine.index_file(path)

    chunks = await storage.list_chunks_by_source(path, limit=None)
    assert chunks
    assert any("alpha" in c.metadata.tags for c in chunks)
    assert any(c.metadata.valid_from_unix == 1704067200 for c in chunks)

    # The declaration reader sees the same text the chunker does.
    declared = "---\nredaction: documents-patterns\n---\n# T\n"
    assert declared_exemption(Path("x.md"), declared) == "documents-patterns"


def test_an_edit_above_a_chunk_does_not_change_the_chunks_below_it(bounded_config):
    """#1788's no-embed path must survive bounded chunking.

    ``compute_diff`` routes any hash-equal chunk whose ``retrieval_context``
    moved to ``to_upsert`` — a re-embed, and a re-run of the LLM enrichment
    whose cache is keyed on that same string. A description carrying the
    chunk's line range therefore made one inserted line re-embed every chunk
    below it, where the unbounded path refreshed the ranges and embedded
    nothing.
    """
    body = "".join(f"line {i} with enough words to split the body\n" for i in range(120))
    source = Chunk(
        content=body,
        metadata=ChunkMetadata(source_file=Path("notes.md"), start_line=1, end_line=120),
    )
    before = bound_chunks([source], bounded_config)
    assert len(before) > 3, "the fixture must actually split"

    shifted = Chunk(
        content="a new first line\n" + body,
        metadata=ChunkMetadata(source_file=Path("notes.md"), start_line=1, end_line=121),
    )
    after = bound_chunks([shifted], bounded_config)

    # Same bytes -> same description, so the differ sees no reason to embed.
    by_hash = {c.content_hash: c.metadata.retrieval_context for c in before}
    survivors = [c for c in after if c.content_hash in by_hash]
    assert survivors, "at least one body must survive the insertion unchanged"
    for chunk in survivors:
        assert chunk.metadata.retrieval_context == by_hash[chunk.content_hash]

    # And the line ranges still moved, which is what the cheap refresh writes.
    assert any(c.metadata.start_line != 1 for c in after)


def test_a_description_that_overflows_only_once_composed_is_trimmed(bounded_config):
    """Body and context each fit; the composed input is what the embedder sees.

    ``IndexingConfig`` cannot price the separator or the tokenizer's special
    tokens — it runs before any tokenizer is loaded — so a model whose overhead
    exceeds the constant reserve can compose past the budget from a body and a
    description that each fit. Failing there would fail the whole file for a
    description that is free to be shorter.

    The overflow is created by tightening ``model`` on the budget instance
    rather than by building an invalid config, because the config validator
    exists precisely to make that config unbuildable. The precondition is
    asserted, so this cannot quietly stop exercising the trimming branch.
    """
    budget = TokenBudget(bounded_config)
    body = "x" * bounded_config.hard_max_chunk_tokens
    description = "d" * (bounded_config.chunk_context_tokens * 4)
    trimmed = budget.trim(description, budget.context)

    # Precondition: with the description trimmed only against the *context*
    # budget, the composed input does not fit. Without this the test would pass
    # with the trimming branch deleted.
    budget.model = budget.count(trimmed) + budget.count(body)
    composed = budget.count(trimmed + "\n\n" + body, special=True)
    assert composed > budget.model, (composed, budget.model)

    chunk = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("a.md")))
    budget.describe(chunk, description)

    assert chunk.metadata.retrieval_context, "the description must not be emptied"
    assert len(chunk.metadata.retrieval_context) < len(trimmed), "it must have been trimmed"
    assert budget.count(chunk.retrieval_content, special=True) <= budget.model
    # ``validate`` runs inside ``describe`` and must not have raised.
    budget.validate(chunk)


def _spy_checks(budget, monkeypatch):
    """Record which ``validate_*`` checks ``describe`` runs, still running them."""
    calls: list[str] = []
    for name in ("validate_description", "validate_body", "validate_composed"):
        real = getattr(budget, name)

        def spy(chunk, _real=real, _name=name):
            calls.append(_name)
            return _real(chunk)

        monkeypatch.setattr(budget, name, spy)
    return calls


def test_describe_skips_only_the_checks_it_has_already_measured(bounded_config, monkeypatch):
    """A fitting description is not re-measured; the body always is.

    ``trim`` returns a verified prefix, and ``describe`` has just counted the
    composition, so re-running those two checks only re-tokenizes the chunk.
    """
    budget = TokenBudget(bounded_config)
    calls = _spy_checks(budget, monkeypatch)
    chunk = Chunk(content="x" * 10, metadata=ChunkMetadata(source_file=Path("a.md")))
    budget.describe(chunk, "a short description")
    assert calls == ["validate_body"]


def test_describe_without_a_description_checks_the_heading_composition(bounded_config, monkeypatch):
    budget = TokenBudget(bounded_config)
    calls = _spy_checks(budget, monkeypatch)
    chunk = Chunk(
        content="x" * 10,
        metadata=ChunkMetadata(source_file=Path("a.md"), heading_hierarchy=("h" * 300,)),
    )
    with pytest.raises(ValueError, match="description exceeds"):
        budget.describe(chunk, "")
    assert calls == ["validate_description"]


@pytest.mark.parametrize("description", ["", "a short description"])
def test_describe_still_refuses_an_oversized_body(bounded_config, description):
    budget = TokenBudget(bounded_config)
    body = "x" * (bounded_config.hard_max_chunk_tokens + 1)
    chunk = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("a.md")))
    with pytest.raises(ValueError, match="body exceeds"):
        budget.describe(chunk, description)


def test_describe_checks_a_composition_the_search_never_measured(bounded_config, monkeypatch):
    """No description length fits: the one character kept was never counted."""
    budget = TokenBudget(bounded_config)
    body = "x" * 10
    budget.model = budget.count(body, special=True)
    calls = _spy_checks(budget, monkeypatch)
    chunk = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("a.md")))
    with pytest.raises(ValueError, match="composed retrieval input exceeds"):
        budget.describe(chunk, "description")
    assert chunk.metadata.retrieval_context == "d"
    assert calls == ["validate_description", "validate_composed"]


def test_describe_trusts_the_search_measurement_when_a_length_fit(bounded_config, monkeypatch):
    budget = TokenBudget(bounded_config)
    body = "x" * 10
    description = "d" * 40
    budget.model = budget.count(description[:5] + "\n\n" + body, special=True)
    calls = _spy_checks(budget, monkeypatch)
    chunk = Chunk(content=body, metadata=ChunkMetadata(source_file=Path("a.md")))
    budget.describe(chunk, description)
    assert 0 < len(chunk.metadata.retrieval_context) < len(description)
    assert budget.count(chunk.retrieval_content, special=True) <= budget.model
    assert calls == ["validate_description", "validate_body"]


def test_the_configuration_reserves_room_for_composing(tmp_path):
    """The validator must refuse a split that only overflows once composed."""
    from memtomem.config import _COMPOSED_INPUT_RESERVE

    assert _COMPOSED_INPUT_RESERVE > 0

    def build(model: int) -> None:
        IndexingConfig(
            hard_max_chunk_tokens=100,
            chunk_tokenizer_path=str(tmp_path / "t.json"),
            chunk_context_tokens=_COMPOSED_INPUT_RESERVE,
            chunk_model_tokens=model,
        )

    body_plus_context = 100 + _COMPOSED_INPUT_RESERVE

    # The case that distinguishes this rule from the one it replaced. The old
    # check was ``body + context >= model``, which accepts this; the reserve is
    # the whole point, so a test that never builds a config in the gap pins
    # nothing.
    assert _COMPOSED_INPUT_RESERVE > 1, "the gap below needs room to exist"
    with pytest.raises(ValueError, match="chunk model budget must exceed"):
        build(body_plus_context + _COMPOSED_INPUT_RESERVE // 2)

    # Refused under both rules: body and context alone already fill the model.
    with pytest.raises(ValueError, match="chunk model budget must exceed"):
        build(body_plus_context)

    # Accepted: past the reserve.
    build(body_plus_context + _COMPOSED_INPUT_RESERVE + 1)


def test_every_bounded_piece_keeps_its_entry_time(bounded_config):
    """ADR-0043 §5: a hard-budget split is still the entry it came from, so each
    piece is dated by that entry's ``> created:`` line."""
    from datetime import datetime, timezone

    written = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    source = Chunk(
        content="word " * 4000,
        metadata=ChunkMetadata(source_file=Path("note.md"), entry_created_at=written),
    )

    chunks = bound_chunks([source], bounded_config)

    assert len(chunks) > 1
    assert {c.metadata.entry_created_at for c in chunks} == {written}
