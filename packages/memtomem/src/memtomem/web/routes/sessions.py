"""Session (episodic memory) endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from memtomem.web.deps import get_project_context_root, get_storage
from memtomem.web.routes._writer_wait import WRITER_BUSY_READ_DETAIL, writer_busy_as_503
from memtomem.web.schemas.sessions import (
    SessionEntitiesResponse,
    SessionEntityOut,
    SessionEventsResponse,
    SessionEventOut,
    SessionOut,
    SessionsListResponse,
)

router = APIRouter(prefix="/sessions", tags=["sessions"])


@router.get("", response_model=SessionsListResponse)
async def list_sessions(
    agent_id: str | None = Query(None),
    since: str | None = Query(None, description="ISO date filter"),
    limit: int = Query(50, ge=1, le=500),
    storage=Depends(get_storage),
) -> SessionsListResponse:
    """List episodic memory sessions."""
    with writer_busy_as_503(WRITER_BUSY_READ_DETAIL):
        rows = await storage.list_sessions(agent_id=agent_id, since=since, limit=limit)
    sessions = [SessionOut(**r) for r in rows]
    return SessionsListResponse(sessions=sessions, total=len(sessions))


@router.get("/{session_id:path}/events", response_model=SessionEventsResponse)
async def get_session_events(
    session_id: str,
    storage=Depends(get_storage),
) -> SessionEventsResponse:
    """Get events for a specific session.

    ``:path`` rather than the default string converter: an external-proposal
    session id embeds a caller-supplied ``source`` (``formation.py``) that can
    contain ``/``, and the default converter 404s on those. The id is only ever
    a SQL parameter here, never a filesystem path, so matching slashes is safe.
    """
    with writer_busy_as_503(WRITER_BUSY_READ_DETAIL):
        events = await storage.get_session_events(session_id)
    out = [SessionEventOut(**e) for e in events]
    return SessionEventsResponse(session_id=session_id, events=out, total=len(out))


@router.get("/{session_id:path}/entities", response_model=SessionEntitiesResponse)
async def get_session_entities(
    session_id: str,
    storage=Depends(get_storage),
    project_context_root=Depends(get_project_context_root),
) -> SessionEntitiesResponse:
    """List the visible entities currently indexed for chunks this session wrote."""
    rows, reason = await storage.get_session_entities(
        session_id, project_context_root=project_context_root
    )
    return SessionEntitiesResponse(
        session_id=session_id,
        status="incomplete" if reason else "complete",
        reason=reason,
        entities=None if reason else [SessionEntityOut(**row) for row in rows],
    )
