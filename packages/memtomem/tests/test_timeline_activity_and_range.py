"""Regression tests for GET /api/timeline since/until bounds and GET /api/timeline/activity."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from memtomem.config import Mem2MemConfig, StorageConfig
from memtomem.models import Chunk, ChunkMetadata, ChunkType
from memtomem.storage.sqlite_backend import SqliteBackend
from memtomem.web.app import create_app


async def _make_app_with_sqlite(tmp_path: Path):
    db_path = tmp_path / "timeline.db"
    sc = StorageConfig(sqlite_path=db_path)
    storage = SqliteBackend(sc)
    await storage.initialize()
    cfg = Mem2MemConfig(storage=sc)
    app = create_app()
    app.state.config = cfg
    app.state.storage = storage
    return app, storage


def _chunk(source: Path, content: str, created_at: datetime, namespace: str = "default") -> Chunk:
    return Chunk(
        id=uuid.uuid4(),
        content=content,
        metadata=ChunkMetadata(
            source_file=source,
            chunk_type=ChunkType.MARKDOWN_SECTION,
            start_line=1,
            end_line=2,
            namespace=namespace,
        ),
        created_at=created_at,
        updated_at=created_at,
    )


class TestTimelineRangeAndActivity:
    async def test_since_until_overrides_days_and_supports_historical_windows(
        self, tmp_path: Path
    ) -> None:
        app, storage = await _make_app_with_sqlite(tmp_path)
        try:
            src = tmp_path / "notes.md"
            old_dt = datetime(2023, 3, 15, 10, 0, tzinfo=timezone.utc)
            recent_dt = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
            await storage.upsert_chunks(
                [
                    _chunk(src, "old memory", old_dt),
                    _chunk(src, "recent memory", recent_dt),
                ]
            )

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get(
                    "/api/timeline",
                    params={
                        "days": 1,  # ignored because since/until are supplied
                        "since": "2023-03-01T00:00:00Z",
                        "until": "2023-04-01T00:00:00Z",
                    },
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["total"] == 1
                assert body["chunks"][0]["content"] == "old memory"
                assert body["has_more"] is False

                # since-only: returns rows on/after since, ignoring days
                r_since = await client.get(
                    "/api/timeline",
                    params={"days": 1, "since": "2026-01-01T00:00:00Z"},
                )
                assert r_since.status_code == 200
                assert [c["content"] for c in r_since.json()["chunks"]] == ["recent memory"]

                # until-only: drops days window and returns all history before until
                r_until = await client.get(
                    "/api/timeline",
                    params={"days": 1, "until": "2024-01-01T00:00:00Z"},
                )
                assert r_until.status_code == 200
                assert [c["content"] for c in r_until.json()["chunks"]] == ["old memory"]
        finally:
            await storage.close()

    async def test_since_until_rejects_naive_and_inverted_bounds(self, tmp_path: Path) -> None:
        app, storage = await _make_app_with_sqlite(tmp_path)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                r1 = await client.get("/api/timeline", params={"since": "2026-01-01T00:00:00"})
                assert r1.status_code == 422

                r2 = await client.get("/api/timeline", params={"until": "2026-01-02T00:00:00"})
                assert r2.status_code == 422

                r3 = await client.get(
                    "/api/timeline",
                    params={
                        "since": "2026-02-01T00:00:00Z",
                        "until": "2026-02-01T00:00:00Z",
                    },
                )
                assert r3.status_code == 422
        finally:
            await storage.close()

    async def test_activity_dst_boundaries_and_naive_row_and_system_exclusion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, storage = await _make_app_with_sqlite(tmp_path)
        try:
            # Pin "now" in timeline.py to 2026-07-10T12:00:00Z so both winter
            # (2026-01-15) and summer (2026-07-01) fall within days=365.
            import memtomem.web.routes.timeline as tl_mod

            fixed_now = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)
            monkeypatch.setattr(tl_mod, "_now_in_tz", lambda tz: fixed_now.astimezone(tz))

            src = tmp_path / "dst.md"
            # Summer EDT (UTC-4): 2026-07-01T04:30:00Z -> 2026-07-01 00:30 EDT
            # Winter EST (UTC-5): 2026-01-15T04:30:00Z -> 2026-01-14 23:30 EST
            # Seoul KST (UTC+9):  2026-07-01T15:30:00Z -> 2026-07-02 00:30 KST
            await storage.upsert_chunks(
                [
                    _chunk(src, "summer ny", datetime(2026, 7, 1, 4, 30, tzinfo=timezone.utc)),
                    _chunk(src, "winter ny", datetime(2026, 1, 15, 4, 30, tzinfo=timezone.utc)),
                    _chunk(
                        src, "seoul next day", datetime(2026, 7, 1, 15, 30, tzinfo=timezone.utc)
                    ),
                    _chunk(
                        src,
                        "system hidden",
                        datetime(2026, 7, 2, 12, 0, tzinfo=timezone.utc),
                        namespace="archive:internal",
                    ),
                    _chunk(
                        src,
                        "future clock skew",
                        datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc),
                    ),
                ]
            )
            # Rewrite one stored row's created_at to a naive ISO timestamp;
            # must be treated as UTC (not server local tz):
            # 2026-07-03T02:00:00 -> 2026-07-02 EDT / 2026-07-03 KST.
            naive_chunk = _chunk(
                src, "naive utc row", datetime(2026, 7, 3, 2, 0, tzinfo=timezone.utc)
            )
            await storage.upsert_chunks([naive_chunk])
            storage._get_db().execute(
                "UPDATE chunks SET created_at = ? WHERE id = ?",
                ("2026-07-03T02:00:00", str(naive_chunk.id)),
            )
            storage._get_db().commit()

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                ny_resp = await client.get(
                    "/api/timeline/activity",
                    params={"days": 365, "tz": "America/New_York"},
                )
                assert ny_resp.status_code == 200
                ny_data = ny_resp.json()
                assert ny_data["tz"] == "America/New_York"
                assert ny_data["counts"].get("2026-07-01") == 2  # 04:30Z & 15:30Z both July 1 EDT
                assert ny_data["counts"].get("2026-01-14") == 1  # 04:30Z -> Jan 14 EST
                assert "2026-01-15" not in ny_data["counts"]
                assert ny_data["counts"].get("2026-07-02") == 1  # naive 02:00Z -> July 2 EDT
                assert "2026-07-15" not in ny_data["counts"]  # future clock-skew row excluded
                assert ny_data["total_chunks"] == 4  # system namespace + future excluded

                kst_resp = await client.get(
                    "/api/timeline/activity",
                    params={"days": 365, "tz": "Asia/Seoul"},
                )
                assert kst_resp.status_code == 200
                kst_data = kst_resp.json()
                assert kst_data["counts"].get("2026-07-02") == 1  # 2026-07-01T15:30Z -> July 2 KST
                assert kst_data["counts"].get("2026-07-03") == 1  # naive 02:00Z -> July 3 11:00 KST
        finally:
            await storage.close()

    @pytest.mark.parametrize(
        "bad_tz",
        [
            "../etc/passwd",
            "/etc/passwd",
            "Not/A_Real_Zone",
            "UTC\x00evil",
            "",
        ],
    )
    async def test_activity_invalid_tz_returns_422(self, tmp_path: Path, bad_tz: str) -> None:
        app, storage = await _make_app_with_sqlite(tmp_path)
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/api/timeline/activity", params={"days": 30, "tz": bad_tz})
                assert resp.status_code == 422
        finally:
            await storage.close()
