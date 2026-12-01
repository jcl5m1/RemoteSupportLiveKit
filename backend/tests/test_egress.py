"""Egress status -> recordings rows: webhook path and the list_egress reconcile."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from livekit import api
from sqlalchemy import select

from app.models import (
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionState,
)
from app.services import egress
from app.services.livekit_tokens import room_name_for

# Real EgressInfo timestamps are Unix nanoseconds (seen from list_egress).
STARTED_NS = 1793375717320593000
ENDED_NS = 1793375728550359000


def test_ts_to_datetime_accepts_seconds_ms_and_ns() -> None:
    expected = datetime(2026, 10, 30, 15, 55, 17, tzinfo=UTC)
    assert egress.ts_to_datetime(1793375717) == expected
    assert egress.ts_to_datetime(1793375717320) == expected
    assert egress.ts_to_datetime(STARTED_NS) == expected


def _track_info(egress_id: str, session_id: uuid.UUID, status, *, done: bool) -> api.EgressInfo:
    info = api.EgressInfo(
        egress_id=egress_id,
        room_name=room_name_for(session_id),
        status=status,
        started_at=STARTED_NS,
        track=api.TrackEgressRequest(track_id="TR_audio1"),
    )
    if done:
        info.ended_at = ENDED_NS
        info.file_results.append(
            api.FileInfo(
                filename=f"sessions/{session_id}/media/caller-audio-TR_audio1.ogg",
                size=12345,
                duration=11_000_000_000,
            )
        )
    return info


async def _session_with_recording(app, egress_id: str) -> uuid.UUID:
    import app.services.egress as egress_module

    session_id = uuid.uuid4()
    async with egress_module.AsyncSessionLocal() as db:
        db.add(
            Session(id=session_id, room_name=room_name_for(session_id), state=SessionState.ACTIVE)
        )
        await db.flush()
        db.add(
            Recording(
                session_id=session_id,
                egress_id=egress_id,
                kind=RecordingKind.TRACK_AUDIO,
                role=ParticipantRole.CALLER,
                track_sid="TR_audio1",
                state=RecordingState.STARTING,
            )
        )
        await db.commit()
    return session_id


async def _recording(egress_id: str) -> Recording:
    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        result = await db.execute(select(Recording).where(Recording.egress_id == egress_id))
        return result.scalar_one()


async def test_egress_webhooks_with_ns_timestamps_complete_the_recording(app) -> None:
    from app.routers.webhooks import _handle_egress

    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    session_id = await _session_with_recording(app, egress_id)

    active = type("Event", (), {"event": "egress_updated"})()
    active.egress_info = _track_info(
        egress_id, session_id, api.EgressStatus.EGRESS_ACTIVE, done=False
    )
    await _handle_egress(None, active)
    assert (await _recording(egress_id)).state == RecordingState.ACTIVE

    ended = type("Event", (), {"event": "egress_ended"})()
    ended.egress_info = _track_info(
        egress_id, session_id, api.EgressStatus.EGRESS_COMPLETE, done=True
    )
    await _handle_egress(None, ended)
    rec = await _recording(egress_id)
    assert rec.state == RecordingState.COMPLETE
    assert rec.gcs_uri and rec.gcs_uri.endswith("caller-audio-TR_audio1.ogg")
    assert rec.mime_type == "audio/ogg"
    # FileInfo.duration is nanoseconds: 11_000_000_000 ns -> 11_000 ms.
    assert rec.duration_ms == 11_000
    assert rec.started_at == datetime(2026, 10, 30, 15, 55, 17, tzinfo=UTC)
    assert rec.ended_at is not None and rec.ended_at > rec.started_at


class _EgressLister:
    def __init__(self, infos: list[api.EgressInfo]) -> None:
        self.infos = infos
        self.requests: list[api.ListEgressRequest] = []

    async def list_egress(self, request: api.ListEgressRequest):
        self.requests.append(request)
        items = [i for i in self.infos if i.egress_id == request.egress_id]
        return api.ListEgressResponse(items=items)


async def test_reconcile_catches_up_missed_webhooks(app) -> None:
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    session_id = await _session_with_recording(app, egress_id)
    lkapi = type("LK", (), {})()
    lkapi.egress = _EgressLister(
        [_track_info(egress_id, session_id, api.EgressStatus.EGRESS_COMPLETE, done=True)]
    )

    assert await egress.reconcile_recordings(lkapi, session_id) == 1
    rec = await _recording(egress_id)
    assert rec.state == RecordingState.COMPLETE
    assert rec.gcs_uri is not None

    # Terminal rows are not polled again.
    lkapi.egress.requests.clear()
    assert await egress.reconcile_recordings(lkapi, session_id) == 0
    assert lkapi.egress.requests == []


class _NotFoundLister:
    async def list_egress(self, request: api.ListEgressRequest):
        raise api.ServerError(code="not_found", msg="object cannot be found", status=404)


async def test_reconcile_marks_long_lost_egress_failed(app) -> None:
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    session_id = await _session_with_recording(app, egress_id)
    lkapi = type("LK", (), {})()
    lkapi.egress = _NotFoundLister()

    # A fresh row might just be racing LiveKit: leave it alone.
    assert await egress.reconcile_recordings(lkapi, session_id) == 0
    assert (await _recording(egress_id)).state == RecordingState.STARTING

    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        rec = (
            await db.execute(select(Recording).where(Recording.egress_id == egress_id))
        ).scalar_one()
        rec.created_at = datetime.now(UTC) - egress.LOST_EGRESS_GRACE * 2
        await db.commit()

    assert await egress.reconcile_recordings(lkapi, session_id) == 1
    assert (await _recording(egress_id)).state == RecordingState.FAILED


class _FlakyTrackEgress:
    """429s the first two starts, then succeeds."""

    def __init__(self) -> None:
        self.calls = 0

    async def start_track_egress(self, request: api.TrackEgressRequest):
        self.calls += 1
        if self.calls <= 2:
            raise api.ServerError(
                code="resource_exhausted",
                msg="concurrent egress sessions limit exceeded",
                status=429,
            )
        return type("Info", (), {"egress_id": "EG_retried"})()


async def test_track_egress_retries_after_concurrency_limit(app, monkeypatch) -> None:
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0, 0.0))

    import app.services.egress as egress_module

    session_id = uuid.uuid4()
    async with egress_module.AsyncSessionLocal() as db:
        db.add(
            Session(
                id=session_id,
                room_name=room_name_for(session_id),
                state=SessionState.ACTIVE,
                recording_enabled=True,
            )
        )
        await db.commit()

    lkapi = type("LK", (), {})()
    lkapi.egress = _FlakyTrackEgress()
    await egress.start_track_egress_with_retry(
        lkapi, session_id, ParticipantRole.CALLER, "TR_audio1", is_video=False
    )

    assert lkapi.egress.calls == 3
    rec = await _recording("EG_retried")
    assert rec.session_id == session_id
    assert rec.track_sid == "TR_audio1"


class _CompositeStarter:
    def __init__(self, egress_id: str) -> None:
        self.egress_id = egress_id

    async def start_room_composite_egress(self, request: api.RoomCompositeEgressRequest):
        return type("Info", (), {"egress_id": self.egress_id})()


async def test_composite_start_tolerates_early_webhook_row(app) -> None:
    # The egress_started webhook can create the row before
    # start_room_composite_egress commits; a blind insert violates the unique
    # egress_id constraint.
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    session_id = await _session_with_recording(app, egress_id)

    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        lkapi = type("LK", (), {})()
        lkapi.egress = _CompositeStarter(egress_id)
        rec = await egress.start_room_composite_egress(lkapi, session)
        assert rec is not None and rec.egress_id == egress_id

    async with egress_module.AsyncSessionLocal() as db:
        rows = (
            await db.execute(select(Recording).where(Recording.egress_id == egress_id))
        ).scalars().all()
        assert len(rows) == 1
