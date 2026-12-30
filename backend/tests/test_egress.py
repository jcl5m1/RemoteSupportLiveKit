"""Egress status -> recordings rows: webhook path and the list_egress reconcile."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

from livekit import api
from sqlalchemy import select

from app.models import (
    ConsentEvent,
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionState,
)
from app.services import egress
from app.services.consent import CONSENT_TEXT_VERSION
from app.services.livekit_tokens import room_name_for

from .conftest import recordings_started

# Real EgressInfo timestamps are Unix nanoseconds (seen from list_egress).
STARTED_NS = 1793375717320593000
ENDED_NS = 1793375728550359000


def test_ts_to_datetime_accepts_seconds_ms_and_ns() -> None:
    expected = datetime(2026, 10, 30, 15, 55, 17, tzinfo=UTC)
    assert egress.ts_to_datetime(1793375717) == expected
    # The fraction stays: the failures page seeks in the file with it (#2616).
    assert egress.ts_to_datetime(1793375717320) == expected.replace(microsecond=320000)
    assert egress.ts_to_datetime(STARTED_NS) == expected.replace(microsecond=320593)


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
            ConsentEvent(
                session_id=session_id,
                role="caller",
                accepted=True,
                consent_text_version=CONSENT_TEXT_VERSION,
            )
        )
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
    assert rec.started_at == datetime(2026, 10, 30, 15, 55, 17, 320593, tzinfo=UTC)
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


async def _recording_session(consent=("caller", "support"), **fields) -> uuid.UUID:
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
        await db.flush()
        for role in consent:
            db.add(
                ConsentEvent(
                    session_id=session_id,
                    role=role,
                    accepted=True,
                    consent_text_version=CONSENT_TEXT_VERSION,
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


# --- Participant Egress (#2318): one egress per person ----------------------


def _limit_error() -> api.ServerError:
    return api.ServerError(
        code="resource_exhausted",
        msg="concurrent egress sessions limit exceeded",
        status=429,
    )


class _FakeEgress:
    """Records participant and composite starts. ``fail_first`` 429s that many
    participant starts first. ``delay`` holds each start open, to widen races."""

    def __init__(self, *, fail_first: int = 0, delay: float = 0.0) -> None:
        self.participant_requests: list[api.ParticipantEgressRequest] = []
        self.composite_requests: list[api.RoomCompositeEgressRequest] = []
        self.track_requests: list[api.TrackEgressRequest] = []
        self.fail_first = fail_first
        self.delay = delay
        self.attempts = 0

    async def start_participant_egress(self, request: api.ParticipantEgressRequest):
        self.attempts += 1
        if self.attempts <= self.fail_first:
            raise _limit_error()
        if self.delay:
            await asyncio.sleep(self.delay)
        self.participant_requests.append(request)
        return type("Info", (), {"egress_id": f"EG_part_{uuid.uuid4().hex[:8]}"})()

    async def start_room_composite_egress(self, request: api.RoomCompositeEgressRequest):
        self.composite_requests.append(request)
        return type("Info", (), {"egress_id": f"EG_comp_{uuid.uuid4().hex[:8]}"})()

    async def list_egress(self, request: api.ListEgressRequest):
        return api.ListEgressResponse()

    async def start_track_egress(self, request: api.TrackEgressRequest):
        self.track_requests.append(request)
        raise AssertionError("support sessions must not start Track Egress")


def _event(name: str, session_id: uuid.UUID, identity: str, track=None):
    event = type("Event", (), {"event": name})()
    event.room = type("Room", (), {"name": room_name_for(session_id)})()
    event.participant = type("P", (), {"identity": identity, "name": identity})()
    if track is not None:
        event.track = track
    return event


def _track(sid: str, track_type) -> object:
    return type("T", (), {"sid": sid, "type": track_type})()


async def _session_recordings(session_id: uuid.UUID) -> list[Recording]:
    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        result = await db.execute(select(Recording).where(Recording.session_id == session_id))
        return list(result.scalars().all())


async def test_participant_path_has_role_prefix_and_mp4() -> None:
    session_id = uuid.uuid4()
    now = datetime(2026, 12, 27, 10, 15, 0, tzinfo=UTC)
    path = egress.participant_path(session_id, ParticipantRole.SUPPORT, now)
    assert path == f"sessions/{session_id}/media/support-participant-20261227T101500Z.mp4"
    assert egress._role_from_filename(path) == ParticipantRole.SUPPORT
    assert egress._kind_from_filename(path) == RecordingKind.PARTICIPANT
    assert egress._mime_type_for_filename(path) == "video/mp4"


async def test_one_participant_egress_per_person_across_join_and_tracks(app) -> None:
    from app.routers.webhooks import _handle_participant_joined, _handle_track_published

    session_id = await _recording_session(
        caller_identity="caller-1", support_identity="support-1"
    )
    fake = _FakeEgress()
    app.state.lkapi.egress = fake
    request = type("Req", (), {"app": app})()

    for identity in ("caller-1", "support-1"):
        joined = _event("participant_joined", session_id, identity)
        await _handle_participant_joined(request, joined)
        # LiveKit retries webhooks: a duplicate join must not start a second egress.
        await _handle_participant_joined(request, joined)
        for sid, kind in (("A", api.TrackType.AUDIO), ("V", api.TrackType.VIDEO)):
            track = _track(f"TR_{identity}_{sid}", kind)
            await _handle_track_published(
                request, _event("track_published", session_id, identity, track)
            )
    await recordings_started()

    assert sorted(r.identity for r in fake.participant_requests) == ["caller-1", "support-1"]
    assert fake.track_requests == []
    for req in fake.participant_requests:
        assert req.room_name == room_name_for(session_id)
        assert req.screen_share is False
        (out,) = req.file_outputs
        assert out.file_type == api.EncodedFileType.MP4
        role = "caller" if req.identity == "caller-1" else "support"
        assert out.filepath.startswith(f"sessions/{session_id}/media/{role}-participant-")
    assert len(fake.composite_requests) == 1

    rows = await _session_recordings(session_id)
    kinds = sorted((r.kind.value, r.role.value if r.role else None) for r in rows)
    assert kinds == [
        ("participant", "caller"),
        ("participant", "support"),
        ("room_composite", None),
    ]
    assert all(r.track_sid is None for r in rows)


async def test_participant_egress_role_mapping(app) -> None:
    from app.routers.webhooks import _handle_participant_joined

    session_id = await _recording_session(
        caller_identity="caller-1", support_identity="support-1"
    )
    fake = _FakeEgress()
    app.state.lkapi.egress = fake
    request = type("Req", (), {"app": app})()

    for identity in ("agent", "stranger", "caller-1", "support-1"):
        joined = _event("participant_joined", session_id, identity)
        await _handle_participant_joined(request, joined)
        await recordings_started()

    assert [r.identity for r in fake.participant_requests] == ["caller-1", "support-1"]
    roles = {r.role for r in await _session_recordings(session_id)}
    assert roles == {ParticipantRole.CALLER, ParticipantRole.SUPPORT}


async def test_participant_egress_skipped_when_recording_disabled(app) -> None:
    from app.routers.webhooks import _handle_participant_joined, _handle_track_published

    session_id = await _recording_session(caller_identity="caller-1")
    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
        session.recording_enabled = False
        await db.commit()

    fake = _FakeEgress()
    app.state.lkapi.egress = fake
    request = type("Req", (), {"app": app})()
    await _handle_participant_joined(request, _event("participant_joined", session_id, "caller-1"))
    await _handle_track_published(
        request,
        _event("track_published", session_id, "caller-1", _track("TR_a", api.TrackType.AUDIO)),
    )
    await recordings_started()
    assert fake.participant_requests == []
    assert await _session_recordings(session_id) == []


async def test_concurrent_starts_for_one_person_start_one_egress(app) -> None:
    # participant_joined and track_published can arrive at the same moment.
    session_id = await _recording_session(caller_identity="caller-1")
    fake = _FakeEgress(delay=0.2)
    lkapi = type("LK", (), {})()
    lkapi.egress = fake

    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None

    await asyncio.gather(
        *(
            egress.start_participant_egress(lkapi, session, ParticipantRole.CALLER, "caller-1")
            for _ in range(3)
        )
    )
    assert len(fake.participant_requests) == 1
    assert len(await _session_recordings(session_id)) == 1


async def test_rejoin_after_egress_ended_starts_a_new_one(app) -> None:
    session_id = await _recording_session(caller_identity="caller-1")
    fake = _FakeEgress()
    lkapi = type("LK", (), {})()
    lkapi.egress = fake

    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
    first = await egress.start_participant_egress(
        lkapi, session, ParticipantRole.CALLER, "caller-1"
    )
    assert first is not None
    async with egress_module.AsyncSessionLocal() as db:
        rec = await db.get(Recording, first.id)
        assert rec is not None
        rec.state = RecordingState.COMPLETE
        await db.commit()

    second = await egress.start_participant_egress(
        lkapi, session, ParticipantRole.CALLER, "caller-1"
    )
    assert second is not None and second.egress_id != first.egress_id
    assert len(fake.participant_requests) == 2


def _participant_info(
    egress_id: str, session_id: uuid.UUID, status, filepath: str, *, done: bool
) -> api.EgressInfo:
    info = api.EgressInfo(
        egress_id=egress_id,
        room_name=room_name_for(session_id),
        status=status,
        started_at=STARTED_NS,
        participant=api.ParticipantEgressRequest(
            identity="support-1",
            file_outputs=[api.EncodedFileOutput(filepath=filepath)],
        ),
    )
    if done:
        info.ended_at = ENDED_NS
        info.file_results.append(
            api.FileInfo(filename=filepath, size=54321, duration=12_000_000_000)
        )
    return info


async def test_participant_egress_webhooks_update_state(app) -> None:
    # Webhook-only row (egress_started before the start call returned): the
    # kind and role come from the requested file path.
    from app.routers.webhooks import _handle_egress

    session_id = await _recording_session(support_identity="support-1")
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    path = f"sessions/{session_id}/media/support-participant-20261227T101500Z.mp4"

    for name, status, done in (
        ("egress_started", api.EgressStatus.EGRESS_STARTING, False),
        ("egress_updated", api.EgressStatus.EGRESS_ACTIVE, False),
        ("egress_ended", api.EgressStatus.EGRESS_COMPLETE, True),
    ):
        event = type("Event", (), {"event": name})()
        event.egress_info = _participant_info(egress_id, session_id, status, path, done=done)
        await _handle_egress(None, event)
        rec = await _recording(egress_id)
        assert rec.kind == RecordingKind.PARTICIPANT
        assert rec.role == ParticipantRole.SUPPORT
        assert rec.track_sid is None

    assert rec.state == RecordingState.COMPLETE
    assert rec.gcs_uri is not None and rec.gcs_uri.endswith(path)
    assert rec.mime_type == "video/mp4"
    assert rec.size_bytes == 54321
    assert rec.duration_ms == 12_000


async def test_participant_egress_retries_after_concurrency_limit(app, monkeypatch) -> None:
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0, 0.0))
    session_id = await _recording_session(caller_identity="caller-1")
    fake = _FakeEgress(fail_first=2)
    lkapi = type("LK", (), {})()
    lkapi.egress = fake

    await egress.start_participant_egress_with_retry(
        lkapi, session_id, ParticipantRole.CALLER, "caller-1"
    )

    assert fake.attempts == 3
    (rec,) = await _session_recordings(session_id)
    assert rec.kind == RecordingKind.PARTICIPANT
    assert rec.role == ParticipantRole.CALLER


async def test_participant_joined_429_schedules_background_retry(app, monkeypatch) -> None:
    from app.routers import webhooks
    from app.routers.webhooks import _handle_participant_joined

    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0))
    session_id = await _recording_session(caller_identity="caller-1")
    fake = _FakeEgress(fail_first=1)
    app.state.lkapi.egress = fake
    request = type("Req", (), {"app": app})()

    await _handle_participant_joined(request, _event("participant_joined", session_id, "caller-1"))
    await recordings_started()
    assert fake.participant_requests == []
    assert (session_id, ParticipantRole.CALLER) in webhooks._pending_participant_retries
    assert webhooks._background_tasks
    await asyncio.gather(*list(webhooks._background_tasks))
    await asyncio.sleep(0)  # let done callbacks run
    assert (session_id, ParticipantRole.CALLER) not in webhooks._pending_participant_retries

    assert [r.identity for r in fake.participant_requests] == ["caller-1"]
    (rec,) = await _session_recordings(session_id)
    assert rec.role == ParticipantRole.CALLER


async def test_one_retry_loop_per_person_while_429(app, monkeypatch) -> None:
    from app.routers import webhooks
    from app.routers.webhooks import _handle_participant_joined, _handle_track_published

    gate = asyncio.Event()

    async def slow_retry(*args) -> None:
        await gate.wait()

    monkeypatch.setattr(egress, "start_participant_egress_with_retry", slow_retry)
    session_id = await _recording_session(caller_identity="caller-1")
    fake = _FakeEgress(fail_first=100)
    app.state.lkapi.egress = fake
    request = type("Req", (), {"app": app})()

    before = len(webhooks._background_tasks)
    await _handle_participant_joined(request, _event("participant_joined", session_id, "caller-1"))
    await recordings_started()
    for sid in ("TR_a", "TR_v"):
        await _handle_track_published(
            request,
            _event("track_published", session_id, "caller-1", _track(sid, api.TrackType.AUDIO)),
        )
        await recordings_started()
    assert fake.attempts == 3  # every webhook tried once
    assert len(webhooks._background_tasks) == before + 1  # but one retry loop
    gate.set()
    await asyncio.gather(*list(webhooks._background_tasks))
    await asyncio.sleep(0)
    assert (session_id, ParticipantRole.CALLER) not in webhooks._pending_participant_retries


class _RacingParticipantEgress:
    """Delivers the egress_started webhook before start_participant_egress returns."""

    def __init__(self, session_id: uuid.UUID, egress_id: str) -> None:
        self.session_id = session_id
        self.egress_id = egress_id

    async def start_participant_egress(self, request: api.ParticipantEgressRequest):
        import app.services.egress as egress_module

        info = _participant_info(
            self.egress_id,
            self.session_id,
            api.EgressStatus.EGRESS_STARTING,
            request.file_outputs[0].filepath,
            done=False,
        )
        async with egress_module.AsyncSessionLocal() as db:
            await egress.apply_egress_info(db, self.session_id, info)
            await db.commit()
        return type("Info", (), {"egress_id": self.egress_id})()


async def test_participant_egress_tolerates_early_webhook_row(app) -> None:
    session_id = await _recording_session(support_identity="support-1")
    egress_id = f"EG_{uuid.uuid4().hex[:12]}"
    lkapi = type("LK", (), {})()
    lkapi.egress = _RacingParticipantEgress(session_id, egress_id)

    import app.services.egress as egress_module

    async with egress_module.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        assert session is not None
    rec = await egress.start_participant_egress(
        lkapi, session, ParticipantRole.SUPPORT, "support-1"
    )
    assert rec is not None and rec.egress_id == egress_id

    (row,) = await _session_recordings(session_id)
    assert row.kind == RecordingKind.PARTICIPANT
    assert row.role == ParticipantRole.SUPPORT


class _FailingParticipantCompositeEgress:
    """Participant egress start fails (non-429); composite works."""

    def __init__(self) -> None:
        self.composite_requests: list[api.RoomCompositeEgressRequest] = []

    async def start_participant_egress(self, request: api.ParticipantEgressRequest):
        raise RuntimeError("participant egress start failed")

    async def start_room_composite_egress(self, request: api.RoomCompositeEgressRequest):
        self.composite_requests.append(request)
        return type("Info", (), {"egress_id": f"EG_comp_{uuid.uuid4().hex[:8]}"})()


async def test_track_published_counts_its_own_role_for_composite(app) -> None:
    from app.routers.webhooks import _handle_track_published

    session_id = await _recording_session(
        caller_identity="caller-1", support_identity="support-1"
    )

    import app.services.egress as egress_module

    # The caller's egress row exists. The support egress fails to start, so
    # only the current event can supply the second role.
    async with egress_module.AsyncSessionLocal() as db:
        db.add(
            Recording(
                session_id=session_id,
                egress_id=f"EG_{uuid.uuid4().hex[:12]}",
                kind=RecordingKind.PARTICIPANT,
                role=ParticipantRole.CALLER,
                state=RecordingState.ACTIVE,
            )
        )
        await db.commit()

    fake_egress = _FailingParticipantCompositeEgress()
    app.state.lkapi.egress = fake_egress
    request = type("Req", (), {"app": app})()
    await _handle_track_published(
        request,
        _event("track_published", session_id, "support-1", _track("TR_s", api.TrackType.AUDIO)),
    )
    await recordings_started()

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
