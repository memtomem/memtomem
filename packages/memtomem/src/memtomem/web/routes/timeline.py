"""Timeline endpoint — chronological chunk browser."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query

from memtomem.models import InvalidFilterSyntaxError, NamespaceFilter
from memtomem.server.tools.search import _resolve_project_context_from_dirs
from memtomem.web.deps import get_config, get_storage
from memtomem.web.namespace_param import NAMESPACE_EXACT_DESCRIPTION, namespace_argument
from memtomem.web.schemas import TimelineActivityResponse, TimelineResponse
from memtomem.web.schemas.core import chunk_to_out

router = APIRouter(prefix="/timeline", tags=["timeline"])


def _now_in_tz(tz_info: ZoneInfo) -> datetime:
    return datetime.now(tz_info)


@router.get("/activity", response_model=TimelineActivityResponse)
async def get_timeline_activity(
    days: int = Query(365, ge=1, le=365),
    tz: str = Query("UTC", description="IANA timezone name (e.g. Asia/Seoul, America/New_York)"),
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> TimelineActivityResponse:
    """Return daily chunk counts bucketed by local calendar date in *tz*."""
    try:
        tz_info = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid IANA timezone: {tz!r}",
        ) from exc

    today_local = _now_in_tz(tz_info).date()
    start_local_date = today_local - timedelta(days=days - 1)
    start_local_dt = datetime(
        start_local_date.year,
        start_local_date.month,
        start_local_date.day,
        tzinfo=tz_info,
    )
    # 1-day buffer before local midnight covers DST transitions and any
    # naive UTC timestamps near the boundary; rows whose converted local
    # date falls before ``start_local_date`` are excluded below.
    since_utc = start_local_dt.astimezone(timezone.utc) - timedelta(days=1)

    ns_filter = NamespaceFilter.parse(
        None,
        system_prefixes=tuple(config.search.system_namespace_prefixes),
    )
    project_context_root = _resolve_project_context_from_dirs(config.indexing.project_memory_dirs)
    created_values = await storage.get_timeline_created_at(
        since=since_utc,
        namespace_filter=ns_filter,
        project_context_root=project_context_root,
    )

    counts: dict[str, int] = {}
    for raw in created_values:
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local_date = dt.astimezone(tz_info).date()
        if local_date < start_local_date or local_date > today_local:
            continue
        key = local_date.isoformat()
        counts[key] = counts.get(key, 0) + 1

    return TimelineActivityResponse(
        counts=counts,
        total_chunks=sum(counts.values()),
        days=days,
        tz=tz,
    )


@router.get("", response_model=TimelineResponse)
async def get_timeline(
    days: int = Query(
        30,
        ge=1,
        le=365,
        description="Lookback window in days; ignored when since or until is supplied",
    ),
    since: datetime | None = Query(None, description="Inclusive UTC/offset ISO-8601 start bound"),
    until: datetime | None = Query(None, description="Exclusive UTC/offset ISO-8601 end bound"),
    source: str | None = Query(None),
    namespace: str | None = Query(None, description="Namespace filter"),
    namespace_exact: str | None = Query(None, description=NAMESPACE_EXACT_DESCRIPTION),
    limit: int = Query(200, ge=1, le=1000),
    storage=Depends(get_storage),
    config=Depends(get_config),
) -> TimelineResponse:
    """Return chunks created within the requested time window, newest first."""
    if since is not None and since.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail="since must include a timezone offset (e.g. Z or +00:00)",
        )
    if until is not None and until.tzinfo is None:
        raise HTTPException(
            status_code=422,
            detail="until must include a timezone offset (e.g. Z or +00:00)",
        )
    if since is not None and until is not None and since >= until:
        raise HTTPException(
            status_code=422,
            detail="since must be earlier than until",
        )
    if since is None and until is None:
        effective_since: datetime | None = datetime.now(timezone.utc) - timedelta(days=days)
        effective_until: datetime | None = None
    else:
        effective_since = since
        effective_until = until
    # A blank value names no namespace. Parsed as given it would be an exact
    # namespace ``""`` that matches no row, so it takes the omitted path, as in
    # ``GET /api/search`` (#3275). Unparseable filter syntax is a request
    # problem: answer 422 like the other routes that parse ``namespace`` (#3288).
    try:
        ns_filter = NamespaceFilter.parse(
            namespace_argument(namespace, namespace_exact),
            system_prefixes=tuple(config.search.system_namespace_prefixes),
        )
    except InvalidFilterSyntaxError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # ADR-0011 PR-D round 9: thread project context so Web timeline
    # surfaces project_shared / project_local rows when the server
    # runs inside a registered project. Without this, the always-on
    # scope filter would silently drop project-tier rows from the
    # timeline view.
    project_context_root = _resolve_project_context_from_dirs(config.indexing.project_memory_dirs)
    chunks = await storage.recall_chunks(
        since=effective_since,
        until=effective_until,
        source_filter=source,
        limit=limit + 1,
        namespace_filter=ns_filter,
        project_context_root=project_context_root,
    )
    has_more = len(chunks) > limit
    out = [chunk_to_out(c) for c in chunks[:limit]]
    return TimelineResponse(chunks=out, total=len(out), has_more=has_more)
