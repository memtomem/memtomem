"""Session handover through the dev HTTP API and a real SQLite store (ADR-0034)."""

from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import uuid4

import pytest
from helpers import make_chunk
from httpx import ASGITransport, AsyncClient

from memtomem.web.app import create_app


SESSION = "agent/team"
URL = f"/api/sessions/{SESSION}/entities"
MARKED = {"provenance": "write-v1"}


@pytest.fixture
async def client(components):
    app = create_app(lifespan=None, mode="dev")
    app.state.config = components.config
    app.state.storage = components.storage
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_live_entities_from_visible_writes_only(client, components, tmp_path, monkeypatch):
    project_root = tmp_path / "current"
    project_root.mkdir()
    monkeypatch.chdir(project_root)
    components.config.indexing.project_memory_dirs = [project_root / ".memtomem" / "memories.local"]
    storage = components.storage
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.entity_backfill_set_state("done")
    chunks = {}
    for source, value in [
        ("first", "Alice"),
        ("second", "alice"),
        ("read", "Bob"),
        ("held", "Hidden"),
        ("current", "Local"),
        ("foreign", "Private"),
        ("other-session", "Unrelated"),
    ]:
        chunk = make_chunk(source=source + ".md")
        if source in {"current", "foreign"}:
            chunk = replace(
                chunk,
                metadata=replace(
                    chunk.metadata, scope="project_local", project_root=tmp_path / source
                ),
            )
        await storage.upsert_chunks([chunk])
        await storage.upsert_entities(
            str(chunk.id), [{"entity_type": "person", "entity_value": value}]
        )
        chunks[source] = chunk
        if source == "held":
            await storage.hold_source(chunk.metadata.source_file, "redaction_blocked")

    written = [
        str(chunks[key].id) for key in ("first", "first", "second", "held", "current", "foreign")
    ]
    await storage.add_session_event(
        SESSION, "add", "", written, {**MARKED, "chunk_count": len(written)}
    )
    await storage.add_session_event(SESSION, "query", "", [str(chunks["read"].id)])
    await storage.create_session("other", "agent", "default", MARKED)
    await storage.add_session_event(
        "other", "add", "", [str(chunks["other-session"].id)], {**MARKED, "chunk_count": 1}
    )
    await storage.end_session(SESSION, None, {})

    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SESSION,
        "status": "complete",
        "reason": None,
        "entities": [
            {"entity_type": "person", "entity_value": "Alice"},
            {"entity_type": "person", "entity_value": "Local"},
        ],
    }

    await storage.upsert_entities(
        str(chunks["first"].id), [{"entity_type": "tool", "entity_value": "SQLite"}]
    )
    await storage.delete_by_source(chunks["second"].metadata.source_file)
    assert (await client.get(URL)).json()["entities"] == [
        {"entity_type": "person", "entity_value": "Local"},
        {"entity_type": "tool", "entity_value": "SQLite"},
    ]


@pytest.mark.parametrize("state", [None, "17", "stale"])
async def test_incomplete_backfill_prevents_even_an_empty_answer(client, storage, state):
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.end_session(SESSION, None, {})
    if state is None:
        db = storage._get_db()
        db.execute("DELETE FROM _memtomem_meta WHERE key='entity_backfill_v1'")
        db.commit()
    else:
        await storage.entity_backfill_set_state(state)
    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SESSION,
        "status": "incomplete",
        "reason": "entity_backfill_incomplete",
        "entities": None,
    }


@pytest.mark.parametrize(
    ("metadata", "event", "reason"),
    [
        ({}, None, "unmarked_session"),
        ({**MARKED, "provenance_incomplete": True}, None, "provenance_incomplete"),
        (MARKED, ([], {**MARKED, "truncated": True, "chunk_count": 0}), "incomplete_event"),
        (MARKED, ([], {**MARKED, "chunk_count": 1}), "incomplete_event"),
        (MARKED, (["invalid"], {**MARKED, "chunk_count": 1}), "malformed_chunk_id"),
    ],
)
async def test_incomplete_provenance_withholds_all_entities(
    client, storage, metadata, event, reason
):
    await storage.create_session(SESSION, "agent", "default", metadata)
    await storage.entity_backfill_set_state("done")
    chunk = make_chunk()
    await storage.upsert_chunks([chunk])
    await storage.upsert_entities(
        str(chunk.id), [{"entity_type": "person", "entity_value": "Partial"}]
    )
    await storage.add_session_event(
        SESSION, "add", "", [str(chunk.id)], {**MARKED, "chunk_count": 1}
    )
    if event:
        await storage.add_session_event(SESSION, "add", "", *event)
    await storage.end_session(SESSION, None, {})
    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SESSION,
        "status": "incomplete",
        "reason": reason,
        "entities": None,
    }


@pytest.mark.parametrize("event_recorded", [False, True], ids=["before-event", "after-event"])
async def test_active_session_withholds_entities(client, storage, event_recorded):
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.entity_backfill_set_state("done")
    chunk = make_chunk()
    await storage.upsert_chunks([chunk])
    await storage.upsert_entities(
        str(chunk.id), [{"entity_type": "person", "entity_value": "Alice"}]
    )
    if event_recorded:
        await storage.add_session_event(
            SESSION, "add", "", [str(chunk.id)], {**MARKED, "chunk_count": 1}
        )

    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json() == {
        "session_id": SESSION,
        "status": "incomplete",
        "reason": "session_active",
        "entities": None,
    }


async def test_marked_session_without_writes_and_unknown_session(client, storage):
    assert (await client.get(URL)).status_code == 404
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.entity_backfill_set_state("done")
    await storage.add_session_event(SESSION, "query", "", [str(uuid4())])
    await storage.end_session(SESSION, None, {})
    assert (await client.get(URL)).json() == {
        "session_id": SESSION,
        "status": "complete",
        "reason": None,
        "entities": [],
    }


async def test_backfill_gate_and_entities_share_a_snapshot(client, storage, monkeypatch):
    from memtomem.storage.mixins import sessions

    chunk = make_chunk()
    await storage.upsert_chunks([chunk])
    await storage.upsert_entities(
        str(chunk.id), [{"entity_type": "person", "entity_value": "Alice"}]
    )
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.add_session_event(
        SESSION, "add", "", [str(chunk.id)], {**MARKED, "chunk_count": 1}
    )
    await storage.entity_backfill_set_state("done")
    await storage.end_session(SESSION, None, {})
    collect = sessions.collect_provenance_chunk_ids

    def change_coverage_after_gate(events):
        ids = collect(events)
        db = storage._get_db()
        with db:
            db.execute("UPDATE _memtomem_meta SET value='stale' WHERE key='entity_backfill_v1'")
            db.execute("DELETE FROM chunk_entities WHERE chunk_id=?", (str(chunk.id),))
        return ids

    monkeypatch.setattr(sessions, "collect_provenance_chunk_ids", change_coverage_after_gate)
    first = (await client.get(URL)).json()
    assert first["status"] == "complete"
    assert first["entities"] == [{"entity_type": "person", "entity_value": "Alice"}]
    second = (await client.get(URL)).json()
    assert second["status"] == "incomplete"
    assert second["entities"] is None


@pytest.mark.parametrize("reason", ["incomplete_event", "malformed_event"])
async def test_early_entity_response_releases_reader_snapshot(client, storage, monkeypatch, reason):
    await storage.create_session(SESSION, "agent", "default", MARKED)
    await storage.entity_backfill_set_state("done")
    # Every row stops collection, so the cursor has unread rows regardless of scan order.
    for _ in range(3):
        await storage.add_session_event(SESSION, "add", "", [], {**MARKED, "chunk_count": 1})
    if reason == "malformed_event":
        db = storage._get_db()
        with db:
            db.execute(
                "UPDATE session_events SET metadata = 'invalid json' WHERE session_id = ?",
                (SESSION,),
            )
    await storage.end_session(SESSION, None, {})

    lease = storage._lease_txn_read_db
    observed_states = []

    @asynccontextmanager
    async def read_at_lease_release():
        async with lease() as reader:
            yield reader
            await storage.entity_backfill_set_state("stale")
        # Reborrow before the first request's frame unwinds and destroys its locals.
        observed_states.append(await storage.entity_backfill_get_state())

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_read_pool", storage._read_pool[:1])
        patch.setattr(storage, "_lease_txn_read_db", read_at_lease_release)
        response = await client.get(URL)

    assert response.status_code == 200
    assert response.json() == {
        "session_id": SESSION,
        "status": "incomplete",
        "reason": reason,
        "entities": None,
    }
    assert observed_states == ["stale"]
