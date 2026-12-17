"""Shared read contract for a session's recorded chunk writes."""

import hashlib
import json
from collections.abc import Iterable
from uuid import UUID

from memtomem.models import Chunk

PROVENANCE_KIND = "write-v1"


def chunk_context(chunk: Chunk) -> str:
    """Bind the body hash to its full heading path, preserving component boundaries."""
    payload = json.dumps([chunk.content_hash, chunk.metadata.heading_hierarchy])
    return hashlib.sha256(payload.encode()).hexdigest()


def context_digest(contexts: Iterable[str]) -> str:
    """One fixed-size digest per event over ordered, fixed-width SHA-256 hashes."""
    return hashlib.sha256("".join(contexts).encode()).hexdigest()


def write_contexts_match(events: Iterable[dict], chunks: Iterable[Chunk]) -> bool:
    """Compare validated writes to the actual summary inputs, in each event's order.

    Older write-v1 events lack the optional digest. Check every newer event,
    even when another write recorded the same id under a different heading.
    """
    current = {chunk.id: chunk_context(chunk) for chunk in chunks}
    for event in events:
        meta = event.get("metadata")
        if not isinstance(meta, dict) or meta.get("provenance") != PROVENANCE_KIND:
            continue
        if "context_sha256" in meta:
            actual = context_digest(current.get(UUID(cid), "") for cid in event["chunk_ids"])
            if actual != meta["context_sha256"]:
                return False
    return True


def collect_provenance_chunk_ids(events: Iterable[dict]) -> tuple[list[UUID], str | None]:
    """Return the distinct ids from marked write-provenance events.

    ``session_events.chunk_ids`` is shared with query/read events, so the
    event marker — not a non-empty id list — is the authority. ``None`` is
    not used for the empty case: a marked session with zero write events
    authoritatively wrote nothing and must not widen into the legacy
    namespace/time-window scan.

    The failure reason is a fixed diagnostic token. Raw event values may
    be caller supplied and can be secret-shaped, so they are never copied
    into logs.
    """
    chunk_ids: list[UUID] = []
    seen: set[UUID] = set()

    for event in events:
        metadata = event.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("provenance") != PROVENANCE_KIND:
            continue

        raw_ids = event.get("chunk_ids")
        chunk_count = metadata.get("chunk_count")
        if (
            not isinstance(raw_ids, list)
            or not isinstance(chunk_count, int)
            or isinstance(chunk_count, bool)
            or chunk_count < 0
        ):
            return [], "malformed_event"
        if metadata.get("truncated") or chunk_count != len(raw_ids):
            return [], "incomplete_event"

        for raw_id in raw_ids:
            if not isinstance(raw_id, str):
                return [], "malformed_chunk_id"
            try:
                chunk_id = UUID(raw_id)
            except ValueError:
                return [], "malformed_chunk_id"
            if chunk_id not in seen:
                seen.add(chunk_id)
                chunk_ids.append(chunk_id)

    return chunk_ids, None
