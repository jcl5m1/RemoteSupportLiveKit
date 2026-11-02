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
