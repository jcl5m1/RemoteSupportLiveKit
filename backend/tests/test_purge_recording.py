"""A purge while a recording runs (#2793), and reasons in the failure log (#2795)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from livekit import api

from app.deps import require_admin
from app.models import ParticipantRole, Session, SessionParticipant, SessionState
from app.routers import webhooks
from app.services import egress, failures

from .conftest import recordings_started
from .test_egress import _event, _session_recordings
from .test_recording_start import (
    CALLER,
    SUPPORT,
    _call,
    _failures,
    _join,
    _publish,
    _running,
    _SlowEgress,
)


@pytest.fixture
def slow(app) -> _SlowEgress:
    app.state.lkapi.egress = _SlowEgress()
    return app.state.lkapi.egress


@pytest.fixture
def request_(app):
    return SimpleNamespace(app=app)


@pytest.fixture
def deleted(app, monkeypatch):
    """Sessions whose files the purge deleted. No real storage."""
    ids: list[uuid.UUID] = []

    async def delete(_client, session_id):
        ids.append(session_id)
        return 1

    monkeypatch.setattr("app.services.storage.delete_session_objects", delete)
    app.dependency_overrides[require_admin] = lambda: SimpleNamespace(email="a@test")
    yield ids
    app.dependency_overrides.pop(require_admin, None)


async def _state(sid: uuid.UUID, state: SessionState | None = None) -> SessionState:
    async with egress.AsyncSessionLocal() as db:
        session = await db.get(Session, sid)
        if state is not None:
            session.state, session.ended_at = state, datetime.now(UTC)
            await db.commit()
        return session.state


async def _purge(client, sid: uuid.UUID) -> tuple[int, str | None]:
    r = await client.delete(f"/v1/sessions/{sid}/data")
    return r.status_code, r.json().get("error", {}).get("code")


async def _recorded_call(slow, request) -> uuid.UUID:
    slow.gate.set()
    sid = await _call()
    await _join(request, sid, CALLER)
    await recordings_started()
    return sid


def _saved(request: api.ParticipantEgressRequest, egress_id: str) -> api.EgressInfo:
    info = _running(request, egress_id)
    info.status = api.EgressStatus.EGRESS_COMPLETE
    info.file_results.append(api.FileInfo(filename=request.file_outputs[0].filepath))
    return info


async def test_no_purge_until_the_recording_is_saved(client, slow, request_, deleted) -> None:
    sid = await _recorded_call(slow, request_)
    r = await client.delete(f"/v1/sessions/{sid}/data")
    assert r.status_code == 409
    assert r.json()["error"]["message"] == (
        "The call is active. End the call first, then delete its data."
    )
    assert await _state(sid) is SessionState.ACTIVE  # the call goes on

    await _state(sid, SessionState.COMPLETED)
    assert await _purge(client, sid) == (409, "recording_not_saved")
    [row] = await _session_recordings(sid)
    assert deleted == []

    info = _saved(slow.participant_requests[0], row.egress_id)
    await webhooks._handle_egress(
        request_, api.WebhookEvent(event="egress_ended", egress_info=info)
    )
    assert await _purge(client, sid) == (200, None)
    assert deleted == [sid] and await _session_recordings(sid) == []


async def test_a_lost_end_event_does_not_block_the_purge(client, slow, request_, deleted) -> None:
    sid = await _recorded_call(slow, request_)
    await _state(sid, SessionState.COMPLETED)
    [row] = await _session_recordings(sid)
    slow.running = [_saved(slow.participant_requests[0], row.egress_id)]
    assert await _purge(client, sid) == (200, None)
    assert deleted == [sid]


@pytest.mark.parametrize("state", [SessionState.PENDING, SessionState.CONSENT_DECLINED])
async def test_a_call_that_never_began_can_be_purged(client, deleted, state) -> None:
    sid = await _call()
    await _state(sid, state)
    assert await _purge(client, sid) == (200, None)


async def test_a_late_end_of_the_room_keeps_the_purge(client, request_, deleted) -> None:
    sid = await _call()
    await _state(sid, SessionState.COMPLETED)
    assert await _purge(client, sid) == (200, None)
    await webhooks._handle_room_finished(request_, _event("room_finished", sid, CALLER))
    assert await _state(sid) is SessionState.PURGED


class _Limit(_SlowEgress):
    """The first ``persons`` starts of a person and ``rooms`` of the room get a 429."""

    def __init__(self, persons: int, rooms: int = 0) -> None:
        super().__init__()
        self.gate.set()
        self.persons, self.rooms = persons, rooms

    async def start_participant_egress(self, request):
        if self.persons:
            self.persons -= 1
            raise api.ServerError(code="resource_exhausted", msg="x", status=429)
        return await super().start_participant_egress(request)

    async def start_room_composite_egress(self, request):
        if self.rooms:
            self.rooms -= 1
            raise api.ServerError(code="resource_exhausted", msg="x", status=429)
        return await super().start_room_composite_egress(request)


async def _two_people(request) -> uuid.UUID:
    sid = await _call()
    for person in (CALLER, SUPPORT):
        await _join(request, sid, person)
        await recordings_started()
        await _publish(request, sid, person)
        await recordings_started()
    return sid


@pytest.mark.parametrize("limit", [(1, 0), (0, 99)])
async def test_the_limit_stays_the_reason_when_the_call_ends(
    app, request_, monkeypatch, limit
) -> None:
    """A 429, and the call ends before the next try."""
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.5, 0.1))
    monkeypatch.setattr(failures.settings, "failure_min_call_seconds", 0)
    app.state.lkapi.egress = _Limit(*limit)
    if limit[0]:
        sid = await _call()
        await _join(request_, sid, CALLER)
        await recordings_started()
    else:
        sid = await _two_people(request_)
    await webhooks._handle_room_finished(request_, _event("room_finished", sid, CALLER))
    await asyncio.gather(*list(webhooks._background_tasks))
    logged = await _failures(sid)
    assert "recording_refused" in logged and "recording_missing" not in logged


@pytest.mark.parametrize("limit", [(1, 0), (0, 1)])
async def test_a_retry_that_works_removes_the_refusal(app, request_, monkeypatch, limit) -> None:
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.5, 0.1))
    app.state.lkapi.egress = _Limit(*limit)
    if limit[0]:
        sid = await _call()
        await _join(request_, sid, CALLER)
        await recordings_started()
    else:
        sid = await _two_people(request_)
    assert await _failures(sid) == ["recording_refused"]
    await asyncio.gather(*list(webhooks._background_tasks))
    assert await _failures(sid) == []
    assert len(await _session_recordings(sid)) == (1 if limit[0] else 3)


@pytest.mark.parametrize(("mode", "logged"), [("own", []), ("both", ["recording_refused"])])
async def test_our_recorder_records_when_livekit_has_errors(
    app, monkeypatch, mode, logged
) -> None:
    monkeypatch.setattr(webhooks.settings, "recorder_mode", mode)
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0,))

    async def broken(*_):
        raise api.ServerError(code="unavailable", msg="x", status=503)

    monkeypatch.setattr(webhooks, "_resume_room", broken)
    sid = await _call()
    async with egress.AsyncSessionLocal() as db:
        db.add(
            SessionParticipant(
                session_id=sid,
                role=ParticipantRole.CALLER,
                identity=CALLER,
                joined_at=datetime.now(UTC),
            )
        )
        await db.commit()
    await webhooks._resume_call(app.state.lkapi, sid, f"rs_{sid}")
    assert await _failures(sid) == logged
