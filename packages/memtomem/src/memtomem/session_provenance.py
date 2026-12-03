"""Shared read contract for a session's recorded chunk writes."""

from collections.abc import Iterable
from uuid import UUID

PROVENANCE_KIND = "write-v1"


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
