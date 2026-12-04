"""Session-related schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

__all__ = [
    "SessionOut",
    "SessionEventOut",
    "SessionsListResponse",
    "SessionEventsResponse",
    "SessionEntitiesResponse",
]


class SessionOut(BaseModel):
    id: str
    agent_id: str
    started_at: str
    ended_at: str | None = None
    summary: str | None = None
    namespace: str
    metadata: dict = {}


class SessionEventOut(BaseModel):
    event_type: str
    content: str
    chunk_ids: list[str]
    created_at: str
    metadata: dict = {}


class SessionsListResponse(BaseModel):
    sessions: list[SessionOut]
    total: int


class SessionEventsResponse(BaseModel):
    session_id: str
    events: list[SessionEventOut]
    total: int


class SessionEntityOut(BaseModel):
    entity_type: str
    entity_value: str


class SessionEntitiesResponse(BaseModel):
    session_id: str
    status: Literal["complete", "incomplete"]
    reason: str | None
    entities: list[SessionEntityOut] | None
