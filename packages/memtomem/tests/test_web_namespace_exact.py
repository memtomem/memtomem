"""The Web UI's namespace dropdowns select a stored name literally (#3280).

The Search, Timeline and Find Similar dropdowns hold namespace names exactly as
stored, legacy names included: names written before the write gate refused
``,``, ``*`` and ``!system`` still list and still hold rows. Sent as
``namespace=``, such a name is read as filter syntax (``a,b`` as two
namespaces, ``proj*`` as a glob, ``a,b*`` as an error). The UI sends
``namespace_exact=`` instead, which each route matches as one literal name.

The chunks are written with ``upsert_chunks``, below the write gate, the way a
store from before the gate holds them.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from memtomem.models import Chunk, ChunkMetadata

NAMES = (
    "default",
    "a",
    "b",
    "a,b",
    "proj1",
    "proj*",
    "a,b*",
    "x,!system",
    " !system ",
)
_VECTOR = [0.1] * 1024

BARE_SELECTOR_DETAIL = (
    "namespace_exact '!system' is a stored namespace name that is also the selector for "
    "every non-system namespace, so it cannot be selected by name. Rename the namespace "
    "(Namespaces settings in dev mode, or the mem_ns_rename MCP tool) to read it."
)
BOTH_DETAIL = (
    "Pass either namespace (filter syntax) or namespace_exact (one stored name), not both."
)


def _chunk(path: Path, namespace: str, n: int) -> Chunk:
    return Chunk(
        content=f"zephyrword step {n}",
        metadata=ChunkMetadata(source_file=path, namespace=namespace, start_line=n),
        content_hash=f"hash-{uuid4().hex}",
        embedding=list(_VECTOR),
    )


@pytest.fixture
async def seeded(bm25_only_components):
    comp, mem_dir = bm25_only_components
    chunks = [_chunk(mem_dir / f"ns{i}.md", ns, n) for i, ns in enumerate(NAMES) for n in (1, 2)]
    await comp.storage.upsert_chunks(chunks)
    by_ns: dict[str, set[str]] = {}
    for c in chunks:
        by_ns.setdefault(c.metadata.namespace, set()).add(str(c.id))
    # Find Similar reads its neighbours around this chunk and leaves it out.
    source = next(c for c in chunks if c.metadata.namespace == "default")
    return comp, by_ns, str(source.id)


def _web_app(comp):
    from memtomem.web.app import create_app

    app = create_app(lifespan=None, mode="dev")
    app.state.csrf_enforce = False
    app.state.storage = comp.storage
    app.state.search_pipeline = comp.search_pipeline
    app.state.index_engine = comp.index_engine
    app.state.embedder = comp.embedder
    app.state.config = comp.config
    return app


async def _read(comp, surface: str, source_id: str, **params):
    """Return ``(status, ids or detail)`` for one surface."""
    if surface == "search":
        url, params = "/api/search", {"q": "zephyrword", "top_k": 100, **params}
    elif surface == "timeline":
        url = "/api/timeline"
    else:
        url, params = f"/api/chunks/{source_id}/similar", {"top_k": 50, **params}
    async with AsyncClient(
        transport=ASGITransport(app=_web_app(comp)), base_url="http://test"
    ) as client:
        resp = await client.get(url, params=params)
    body = resp.json()
    if resp.status_code != 200:
        return resp.status_code, body["detail"]
    if surface == "timeline":
        return 200, {c["id"] for c in body["chunks"]}
    return 200, {r["chunk"]["id"] for r in body["results"]}


SURFACES = ("search", "timeline", "similar")


def _expected(by_ns, surface: str, source_id: str, *names: str) -> set[str]:
    ids = set().union(*(by_ns[n] for n in names))
    return ids - {source_id} if surface == "similar" else ids


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("name", ["a,b", "proj*", "a,b*", "x,!system", " !system ", "default"])
async def test_namespace_exact_reads_exactly_that_stored_name(seeded, surface, name):
    comp, by_ns, source_id = seeded
    status, got = await _read(comp, surface, source_id, namespace_exact=name)

    assert status == 200, got
    expected = _expected(by_ns, surface, source_id, name)
    assert expected
    assert got == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_blank_namespace_beside_namespace_exact_is_unset(seeded, surface):
    # The UI's old sender left ``namespace`` blank; the literal value still wins.
    comp, by_ns, source_id = seeded
    status, got = await _read(comp, surface, source_id, namespace="", namespace_exact="a,b")

    assert status == 200, got
    assert got == _expected(by_ns, surface, source_id, "a,b")


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_the_bare_selector_name_is_422_with_a_rename_pointer(seeded, surface):
    comp, _, source_id = seeded
    status, detail = await _read(comp, surface, source_id, namespace_exact="!system")

    assert (status, detail) == (422, BARE_SELECTOR_DETAIL)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_both_parameters_is_422(seeded, surface):
    comp, _, source_id = seeded
    status, detail = await _read(comp, surface, source_id, namespace="a", namespace_exact="b")

    assert (status, detail) == (422, BOTH_DETAIL)


# Compatibility: what the change must leave alone. These pass before it too.


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_a_blank_namespace_exact_is_the_default_view(seeded, surface):
    comp, by_ns, source_id = seeded
    status, got = await _read(comp, surface, source_id, namespace_exact="")

    assert status == 200, got
    assert got == _expected(by_ns, surface, source_id, *NAMES)


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_namespace_keeps_its_filter_syntax(seeded, surface):
    comp, by_ns, source_id = seeded
    status, got = await _read(comp, surface, source_id, namespace="a,b")

    assert status == 200, got
    assert got == _expected(by_ns, surface, source_id, "a", "b")


# ---------------------------------------------------------------------------
# The helper: which representation each name reaches the parser in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["default", " !system ", "work:notes"])
def test_a_name_the_parser_reads_exactly_stays_a_string(name):
    from memtomem.web.namespace_param import namespace_argument

    got = namespace_argument(None, name)
    assert type(got) is str
    assert got == name


@pytest.mark.parametrize("name", ["a,b", "proj*", "a,b*", "x,!system"])
def test_a_name_the_parser_would_misread_becomes_a_one_item_list(name):
    from memtomem.web.namespace_param import namespace_argument

    assert namespace_argument(None, name) == [name]


@pytest.mark.parametrize(
    ("namespace", "namespace_exact", "expected"),
    [
        (None, None, None),
        ("", "", None),
        ("a,b", None, "a,b"),
        ("a,b", "", "a,b"),
        ("", "a,b", ["a,b"]),
    ],
)
def test_blank_values_are_unset(namespace, namespace_exact, expected):
    from memtomem.web.namespace_param import namespace_argument

    assert namespace_argument(namespace, namespace_exact) == expected


@pytest.mark.parametrize(
    ("namespace", "namespace_exact", "detail"),
    [("a", "b", BOTH_DETAIL), (None, "!system", BARE_SELECTOR_DETAIL)],
)
def test_refusals(namespace, namespace_exact, detail):
    from memtomem.web.namespace_param import namespace_argument

    with pytest.raises(HTTPException) as exc_info:
        namespace_argument(namespace, namespace_exact)
    assert (exc_info.value.status_code, exc_info.value.detail) == (422, detail)
