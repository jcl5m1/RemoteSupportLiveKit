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


def _started_track_info(
    egress_id: str, session_id: uuid.UUID, filepath: str | None
) -> api.EgressInfo:
    """An ``egress_started`` EgressInfo: no file_results yet."""
    track = api.TrackEgressRequest(track_id="TR_support_audio")
    if filepath is not None:
        track.file.CopyFrom(api.DirectFileOutput(filepath=filepath))
    return api.EgressInfo(
        egress_id=egress_id,
        room_name=room_name_for(session_id),
        status=api.EgressStatus.EGRESS_STARTING,
        track=track,
    )


async def _recording_session(**fields) -> uuid.UUID:
    import app.services.egress as egress_module

    session_id = uuid.uuid4()
    async with egress_module.AsyncSessionLocal() as db:
        db.add(
            Session(
                id=session_id,
                room_name=room_name_for(session_id),
                state=SessionState.ACTIVE,
                recording_enabled=True,
                **fields,
            )
        )
        await db.commit()
    return session_id


async def test_apply_egress_info_takes_role_from_requested_path(app) -> None:
    # egress_started has no file_results; the role must come from the
    # requested file path, or the composite never sees both roles.
    import app.services.egress as egress_module

    session_id = await _recording_session()
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    info = _started_track_info(
        egress_id,
        session_id,
        f"sessions/{session_id}/media/support-audio-TR_support_audio.ogg",
    )
    async with egress_module.AsyncSessionLocal() as db:
        await egress.apply_egress_info(db, session_id, info)
        await db.commit()

    rec = await _recording(egress_id)
    assert rec.role == ParticipantRole.SUPPORT
    assert rec.kind == RecordingKind.TRACK_AUDIO
    assert rec.track_sid == "TR_support_audio"
    assert rec.state == RecordingState.STARTING


class _RacingTrackEgress:
    """Delivers the egress_started webhook before start_track_egress returns."""

    def __init__(self, session_id: uuid.UUID, egress_id: str) -> None:
        self.session_id = session_id
        self.egress_id = egress_id

    async def start_track_egress(self, request: api.TrackEgressRequest):
        import app.services.egress as egress_module

        # No requested path in this info, so the webhook row has role=None.
        info = _started_track_info(self.egress_id, self.session_id, None)
        async with egress_module.AsyncSessionLocal() as db:
            await egress.apply_egress_info(db, self.session_id, info)
            await db.commit()
        return type("Info", (), {"egress_id": self.egress_id})()


async def test_track_egress_fills_role_of_early_webhook_row(app) -> None:
    session_id = await _recording_session()
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"

    import app.services.egress as egress_module

    lkapi = type("LK", (), {})()
    lkapi.egress = _RacingTrackEgress(session_id, egress_id)
    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
    rec = await egress.start_track_egress(
        lkapi, session, ParticipantRole.SUPPORT, "TR_support_audio", is_video=False
    )
    assert rec is not None and rec.role == ParticipantRole.SUPPORT

    async with egress_module.AsyncSessionLocal() as db:
        rows = (
            await db.execute(select(Recording).where(Recording.egress_id == egress_id))
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].role == ParticipantRole.SUPPORT
    assert rows[0].kind == RecordingKind.TRACK_AUDIO
    assert rows[0].track_sid == "TR_support_audio"


class _FailingTrackCompositeEgress:
    """Track egress start fails (as with the unique-key race); composite works."""

    def __init__(self) -> None:
        self.composite_requests: list[api.RoomCompositeEgressRequest] = []

    async def start_track_egress(self, request: api.TrackEgressRequest):
        raise RuntimeError("track egress start failed")

    async def start_room_composite_egress(self, request: api.RoomCompositeEgressRequest):
        self.composite_requests.append(request)
        return type("Info", (), {"egress_id": f"EG_comp_{uuid.uuid4().hex[:8]}"})()


async def test_track_published_counts_its_own_role_for_composite(app) -> None:
    from app.routers.webhooks import _handle_track_published

    session_id = await _recording_session(
        caller_identity="caller-1", support_identity="support-1"
    )

    import app.services.egress as egress_module

    # The caller's track egress row exists. The support track has no row with
    # a role, so only the current event can supply the second role.
    async with egress_module.AsyncSessionLocal() as db:
        db.add(
            Recording(
                session_id=session_id,
                egress_id=f"EG_{uuid.uuid4().hex[:12]}",
                kind=RecordingKind.TRACK_AUDIO,
                role=ParticipantRole.CALLER,
                track_sid="TR_caller_audio",
                state=RecordingState.ACTIVE,
            )
        )
        await db.commit()

    fake_egress = _FailingTrackCompositeEgress()
    app.state.lkapi.egress = fake_egress
    request = type("Req", (), {"app": app})()
    event = type("Event", (), {"event": "track_published"})()
    event.room = type("Room", (), {"name": room_name_for(session_id)})()
    event.participant = type("P", (), {"identity": "support-1"})()
    event.track = type("T", (), {"sid": "TR_support_audio", "type": api.TrackType.AUDIO})()

    await _handle_track_published(request, event)

    assert len(fake_egress.composite_requests) == 1
    async with egress_module.AsyncSessionLocal() as db:
        composite = (
            await db.execute(
                select(Recording).where(
                    Recording.session_id == session_id,
                    Recording.kind == RecordingKind.ROOM_COMPOSITE,
                )
            )
        ).scalar_one()
    assert composite.role is None
