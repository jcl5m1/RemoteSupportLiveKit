"""The recording starts in the background, and none gets lost (#2756)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from livekit import api
from sqlalchemy import delete, select

from app.models import (
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionParticipant,
    SessionState,
)
from app.routers import webhooks
from app.services import egress, failures
from app.services.consent import CONSENT_TEXT_VERSION
from app.services.livekit_tokens import room_name_for

from .conftest import recordings_started
from .test_egress import _event, _FakeEgress, _recording_session, _session_recordings, _track

CALLER, SUPPORT = "caller-1", "support-1"
AUDIO = api.TrackType.AUDIO


def _running(request: api.ParticipantEgressRequest, egress_id: str) -> api.EgressInfo:
    return api.EgressInfo(
        egress_id=egress_id,
        room_name=request.room_name,
        status=api.EgressStatus.EGRESS_ACTIVE,
        participant=request,
    )


class _SlowEgress(_FakeEgress):
    """Each start waits for ``gate``. The first ``errors`` participant starts fail."""

    def __init__(self, errors: int = 0) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.errors = errors
        self.late = 0
        self.running: list[api.EgressInfo] = []

    async def start_participant_egress(self, request):
        await self.gate.wait()
        if self.errors:
            self.errors -= 1
            raise api.ServerError(code="internal", msg="no", status=500)
        started = await super().start_participant_egress(request)
        if self.late:  # LiveKit accepted it, but the answer does not come in time
            self.late -= 1
            self.running.append(_running(request, started.egress_id))
            raise TimeoutError
        return started

    async def start_room_composite_egress(self, request):
        await asyncio.sleep(0.05)
        return await super().start_room_composite_egress(request)

    async def list_egress(self, request):
        return api.ListEgressResponse(items=self.running)


@pytest.fixture
def slow(app) -> _SlowEgress:
    app.state.lkapi.egress = _SlowEgress()
    return app.state.lkapi.egress


@pytest.fixture
def request_(app):
    return type("Req", (), {"app": app})()


async def _call(**fields) -> uuid.UUID:
    return await _recording_session(caller_identity=CALLER, support_identity=SUPPORT, **fields)


async def _join(request, sid: uuid.UUID, identity: str) -> None:
    # LiveKit repeats an event that has no answer in a few seconds.
    async with asyncio.timeout(2):
        await webhooks._handle_participant_joined(
            request, _event("participant_joined", sid, identity)
        )


async def _publish(request, sid: uuid.UUID, identity: str) -> None:
    async with asyncio.timeout(2):
        await webhooks._handle_track_published(
            request, _event("track_published", sid, identity, _track("TR_1", AUDIO))
        )


async def _kinds(sid: uuid.UUID) -> list[tuple[str, str | None]]:
    rows = await _session_recordings(sid)
    return sorted((r.kind.value, r.role.value if r.role else None) for r in rows)


async def _failures(sid: uuid.UUID) -> list[str]:
    async with egress.AsyncSessionLocal() as db:
        return list(
            await db.scalars(
                select(SessionFailure.failure_type).where(SessionFailure.session_id == sid)
            )
        )


COMPLETE = [("participant", "caller"), ("participant", "support"), ("room_composite", None)]


async def test_the_events_get_their_answer_during_a_slow_start(slow, request_) -> None:
    sid = await _call()
    for identity in (CALLER, SUPPORT):
        await _join(request_, sid, identity)
        await _publish(request_, sid, identity)
    assert await _kinds(sid) == []
    slow.gate.set()
    await recordings_started()
    assert await _kinds(sid) == COMPLETE
    assert len(slow.participant_requests) == 2
    assert len(slow.composite_requests) == 1  # both people finished at the same time
    assert webhooks._starting == {}


async def test_an_event_during_a_start_that_fails_starts_it_again(slow, request_) -> None:
    slow.errors = 1
    sid = await _call()
    await _join(request_, sid, CALLER)
    await _publish(request_, sid, CALLER)
    slow.gate.set()
    await recordings_started()
    assert await _kinds(sid) == [("participant", "caller")]
    assert await _failures(sid) == []


async def test_no_consent_gives_no_recording(slow, request_) -> None:
    sid = await _recording_session(
        consent=("caller",), caller_identity=CALLER, support_identity=SUPPORT
    )
    slow.gate.set()
    for identity in (CALLER, SUPPORT):
        await _join(request_, sid, identity)
        await _publish(request_, sid, identity)
    await recordings_started()
    assert await _kinds(sid) == [("participant", "caller")]
    assert slow.composite_requests == []


async def test_recording_switched_off_during_a_start(slow, request_) -> None:
    """The next try reads the call again: it does not use what the event saw."""
    slow.errors = 1
    sid = await _call()
    await _join(request_, sid, CALLER)
    await _publish(request_, sid, CALLER)
    await asyncio.sleep(0.1)  # the first try is at LiveKit
    async with egress.AsyncSessionLocal() as db:
        (await db.get(Session, sid)).recording_enabled = False
        await db.commit()
    slow.gate.set()
    await recordings_started()
    assert slow.errors == 0  # the first try ran
    assert slow.participant_requests == []


async def test_a_call_shorter_than_the_start_is_no_missing_recording(
    slow, request_, monkeypatch
) -> None:
    monkeypatch.setattr(failures.settings, "failure_min_call_seconds", 0)
    sid = await _call()
    await _join(request_, sid, CALLER)
    await asyncio.sleep(0.1)  # the first try is at LiveKit
    await webhooks._handle_room_finished(request_, _event("room_finished", sid, CALLER))
    assert "recording_missing" not in await _failures(sid)
    slow.gate.set()
    await asyncio.gather(*list(webhooks._background_tasks))
    assert await _kinds(sid) == [("participant", "caller")]
    assert "recording_missing" not in await _failures(sid)


async def test_the_stop_of_the_backend_waits_for_a_start(slow, request_) -> None:
    sid = await _call()
    await _join(request_, sid, CALLER)
    asyncio.get_running_loop().call_later(0.1, slow.gate.set)
    await webhooks.finish_starts(5.0)
    assert await _kinds(sid) == [("participant", "caller")]


async def test_the_stop_of_the_backend_does_not_wait_for_ever(slow, request_, caplog) -> None:
    sid = await _call()
    await _join(request_, sid, CALLER)
    await webhooks.finish_starts(0.05)
    assert "did not finish before the stop" in caplog.text
    slow.gate.set()
    await recordings_started()


async def test_a_start_without_an_answer_gives_one_recording(slow, request_) -> None:
    """LiveKit accepted it, but we got a timeout: ask LiveKit before a new try."""
    slow.late = 1
    slow.gate.set()
    sid = await _call()
    await _join(request_, sid, CALLER)
    await recordings_started()
    await _publish(request_, sid, CALLER)
    await recordings_started()
    [row] = await _session_recordings(sid)
    assert (row.role, row.consent_text_version) == (ParticipantRole.CALLER, CONSENT_TEXT_VERSION)
    assert len(slow.participant_requests) == 1
    assert await _failures(sid) == []


async def test_a_database_error_gets_a_new_try(slow, request_, monkeypatch) -> None:
    slow.gate.set()
    real = webhooks._ensure_participant_egress
    errors = [TimeoutError("pool"), TimeoutError("pool")]

    async def ensure(*args):
        if errors:
            raise errors.pop()
        return await real(*args)

    monkeypatch.setattr(webhooks, "_ensure_participant_egress", ensure)
    sid = await _call()
    await _join(request_, sid, CALLER)
    await recordings_started()
    assert await _kinds(sid) == [("participant", "caller")]
    assert await _failures(sid) == []

    errors[:] = [TimeoutError("pool")] * 3
    sid = await _call()
    await _join(request_, sid, CALLER)
    await recordings_started()
    assert await _kinds(sid) == []
    assert await _failures(sid) == ["recording_refused"]


async def test_no_try_after_the_end_of_the_call(slow, request_) -> None:
    slow.errors = 1
    sid = await _call()
    await _join(request_, sid, CALLER)
    await _publish(request_, sid, CALLER)
    await asyncio.sleep(0.1)  # the first try is at LiveKit
    await webhooks._handle_room_finished(request_, _event("room_finished", sid, CALLER))
    slow.gate.set()
    await recordings_started()
    assert (slow.errors, slow.participant_requests) == (0, [])


async def test_a_purge_waits_for_a_start(slow, request_) -> None:
    sid = await _call()
    await _join(request_, sid, CALLER)
    await asyncio.sleep(0.1)

    async def purge() -> None:
        async with egress.AsyncSessionLocal() as db:
            await egress.lock_all_starts(db, sid)
            session = await db.get(Session, sid, with_for_update=True)
            await db.execute(delete(Recording).where(Recording.session_id == sid))
            session.recording_enabled = False
            await db.commit()

    running = asyncio.create_task(purge())
    await asyncio.sleep(0.1)
    await _publish(request_, sid, CALLER)
    slow.gate.set()
    await asyncio.wait_for(running, 5)
    await recordings_started()
    assert await _kinds(sid) == []


async def test_a_person_who_came_back_is_recorded_again(slow, request_, app) -> None:
    """Their events came while the recording of the old connection still ran."""
    slow.gate.set()
    sid = await _call()
    _people(app, (CALLER, True))
    await _join(request_, sid, CALLER)
    await recordings_started()
    [old] = await _session_recordings(sid)

    async def end(egress_id: str) -> None:
        info = _running(slow.participant_requests[0], egress_id)
        info.status = api.EgressStatus.EGRESS_COMPLETE
        event = api.WebhookEvent(event="egress_ended", egress_info=info)
        await webhooks._handle_egress(request_, event)
        await asyncio.gather(*list(webhooks._background_tasks))
        await recordings_started()

    await _join(request_, sid, CALLER)
    await _publish(request_, sid, CALLER)
    await recordings_started()
    assert len(slow.participant_requests) == 1
    await end(old.egress_id)
    assert len(slow.participant_requests) == 2

    # The new recording ends without a new connection: no loop.
    [new] = [r for r in await _session_recordings(sid) if r.egress_id != old.egress_id]
    await end(new.egress_id)
    assert len(slow.participant_requests) == 2


# --- after a start of the backend -------------------------------------------


def _people(app, *people: tuple[str, bool]) -> None:
    """Who is in the room, and if they send a track."""

    async def list_participants(_request):
        return api.ListParticipantsResponse(
            participants=[
                api.ParticipantInfo(
                    identity=identity, tracks=[api.TrackInfo(type=AUDIO)] if sends else []
                )
                for identity, sends in people
            ]
        )

    app.state.lkapi.room.list_participants = list_participants


async def _present(sid: uuid.UUID, *people: tuple[ParticipantRole, str]) -> None:
    async with egress.AsyncSessionLocal() as db:
        for role, identity in people:
            db.add(
                SessionParticipant(
                    session_id=sid, role=role, identity=identity, joined_at=datetime.now(UTC)
                )
            )
        await db.commit()


@pytest.fixture
async def only_this_test(app):
    """``resume_recordings`` looks at all calls: end the calls of other tests."""
    async with egress.AsyncSessionLocal() as db:
        for session in await db.scalars(
            select(Session).where(Session.state == SessionState.ACTIVE)
        ):
            session.state = SessionState.COMPLETED
        await db.commit()


async def test_a_restart_records_the_people_in_the_room(slow, app, only_this_test) -> None:
    slow.gate.set()
    sid = await _call()
    await _present(sid, (ParticipantRole.CALLER, CALLER), (ParticipantRole.SUPPORT, SUPPORT))
    _people(app, (CALLER, True), (SUPPORT, True), ("agent-1", True))
    for _ in range(2):  # the second start of the backend finds all recordings
        await webhooks.resume_recordings(app.state.lkapi)
        await recordings_started()
        assert await _kinds(sid) == COMPLETE


async def test_a_restart_finds_a_recording_without_a_row(slow, app, only_this_test) -> None:
    slow.gate.set()
    sid = await _call()
    await _present(sid, (ParticipantRole.CALLER, CALLER))
    _people(app, (CALLER, True))
    request = api.ParticipantEgressRequest(
        room_name=room_name_for(sid),
        identity=CALLER,
        file_outputs=[
            api.EncodedFileOutput(filepath=egress.participant_path(sid, ParticipantRole.CALLER))
        ],
    )
    slow.running = [_running(request, f"EG_{uuid.uuid4().hex[:8]}")]
    await webhooks.resume_recordings(app.state.lkapi)
    await recordings_started()
    [row] = await _session_recordings(sid)
    assert (row.kind, row.role) == (RecordingKind.PARTICIPANT, ParticipantRole.CALLER)
    assert row.state is RecordingState.ACTIVE
    assert row.consent_text_version == CONSENT_TEXT_VERSION
    assert slow.participant_requests == []


async def test_a_restart_keeps_the_rules(slow, app, only_this_test) -> None:
    """Nobody who is gone, who gave no consent, or who is silent before the notice."""
    slow.gate.set()
    guest = "support-guest-1"
    sid = await _recording_session(caller_identity=CALLER, support_identity=guest)
    await _present(sid, (ParticipantRole.CALLER, CALLER), (ParticipantRole.SUPPORT, guest))
    _people(app, (guest, False))
    await webhooks.resume_recordings(app.state.lkapi)
    await recordings_started()
    assert await _kinds(sid) == []

    async with egress.AsyncSessionLocal() as db:
        (await db.get(Session, sid)).state = SessionState.COMPLETED
        await db.commit()
    refused = await _recording_session(consent=(), caller_identity=CALLER)
    await _present(refused, (ParticipantRole.CALLER, CALLER))
    _people(app, (CALLER, True))
    await webhooks.resume_recordings(app.state.lkapi)
    await recordings_started()
    assert await _kinds(refused) == []


async def test_a_room_that_is_gone_does_not_stop_the_check(slow, app, only_this_test) -> None:
    slow.gate.set()
    calls = [await _call() for _ in range(2)]
    for sid in calls:
        await _present(sid, (ParticipantRole.CALLER, CALLER))
    _people(app, (CALLER, True))
    listed = app.state.lkapi.room.list_participants
    asked: list[str] = []

    async def list_participants(request):
        asked.append(request.room)
        if len(asked) == 1:
            raise api.ServerError(code="not_found", msg="no room", status=404)
        return await listed(request)

    app.state.lkapi.room.list_participants = list_participants
    await webhooks.resume_recordings(app.state.lkapi)
    await recordings_started()
    assert sorted([len(await _kinds(sid)) for sid in calls]) == [0, 1]
    assert len(asked) == 2  # no new try for a room that is gone


@pytest.mark.parametrize("errors", [1, 99])
async def test_a_restart_during_an_error_of_livekit(
    errors, slow, app, only_this_test, monkeypatch
) -> None:
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0))
    slow.gate.set()
    sid = await _call()
    await _present(sid, (ParticipantRole.CALLER, CALLER))
    _people(app, (CALLER, True))
    left = [errors]
    listed = slow.list_egress

    async def list_egress(request):
        left[0] -= 1
        if left[0] >= 0:
            raise api.ServerError(code="unavailable", msg="x", status=503)
        return await listed(request)

    slow.list_egress = list_egress
    await webhooks.resume_recordings(app.state.lkapi)
    await recordings_started()
    if errors == 1:
        assert (await _kinds(sid), await _failures(sid)) == ([("participant", "caller")], [])
    else:
        assert (await _kinds(sid), await _failures(sid)) == ([], ["recording_refused"])
