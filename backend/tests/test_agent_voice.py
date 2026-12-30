"""Upload of the agent's own voice (#2632)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from app.config import get_settings
from app.local_storage import LocalStorageClient
from app.models import (
    ConsentEvent,
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionState,
    TranscriptUtterance,
    UtteranceSource,
)
from app.services import agent_voice, failures
from app.services.livekit_tokens import room_name_for

from .conftest import recordings_started

NOW = datetime.now(UTC)
SERVICE = {"X-Service-Key": get_settings().service_api_key}
REC = "01JGAAAAAAAAAAAAAAAAAAAAAA"
FILE = b"\x00\x00\x00\x20ftypM4A " + b"x" * 100


@pytest.fixture(autouse=True)
async def _clean(app, tmp_path):
    app.state.gcs_client = LocalStorageClient(tmp_path, "http://test", "s")
    async with failures.AsyncSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions CASCADE"))
        await db.commit()


async def _session(*, consent: bool | None = True, spoke=False, **fields) -> uuid.UUID:
    sid = uuid.uuid4()
    async with failures.AsyncSessionLocal() as db:
        db.add(Session(id=sid, room_name=room_name_for(sid), **fields))
        await db.flush()
        if consent is not None:
            db.add(ConsentEvent(session_id=sid, accepted=consent, consent_text_version="v1.0"))
        if spoke:
            db.add(
                TranscriptUtterance(
                    session_id=sid,
                    client_utterance_id="u1",
                    role=ParticipantRole.AGENT,
                    identity="agent",
                    source=UtteranceSource.AGENT_LLM,
                    start_ms=0,
                    text="Hello",
                    ai_enabled=True,
                )
            )
        await db.commit()
    return sid


async def _put(client, sid, *, rec=REC, data=FILE, headers=SERVICE, duration=2000):
    return await client.put(
        f"/v1/sessions/{sid}/agent-voice/{rec}",
        params={"started_at": NOW.isoformat(), "duration_ms": duration},
        content=data,
        headers=headers,
    )


async def _all(model, sid):
    async with failures.AsyncSessionLocal() as db:
        return list((await db.execute(select(model).where(model.session_id == sid))).scalars())


def _files(tmp_path):
    return [p for p in tmp_path.rglob("*") if p.is_file()]


async def test_upload_makes_one_row_and_one_file(client, tmp_path) -> None:
    sid = await _session()
    first = await _put(client, sid)
    assert first.status_code == 200 and first.json()["created"] is True
    again = await _put(client, sid)
    assert again.status_code == 200 and again.json()["created"] is False
    (row,) = await _all(Recording, sid)
    assert (row.kind, row.role, row.state) == (
        RecordingKind.AGENT_VOICE,
        ParticipantRole.AGENT,
        RecordingState.COMPLETE,
    )
    assert row.started_at == NOW and row.duration_ms == 2000 and row.size_bytes == len(FILE)
    assert f"/sessions/{sid}/media/agent-voice-" in row.gcs_uri
    assert row.consent_text_version == "v1.0"  # what the caller accepted
    assert len(_files(tmp_path)) == 1


async def test_only_the_worker_can_upload(client, tmp_path) -> None:
    sid = await _session()
    assert (await _put(client, sid, headers={})).status_code == 401
    assert (await _put(client, sid, headers={"X-Service-Key": "bad"})).status_code == 401
    # Through the public proxy the route does not exist, also with the key.
    public = {**SERVICE, "X-Forwarded-For": "203.0.113.9"}
    assert (await _put(client, sid, headers=public)).status_code == 404
    assert await _all(Recording, sid) == [] and _files(tmp_path) == []


@pytest.mark.parametrize(
    ("session", "status"),
    [
        ({"consent": None}, 409),
        ({"consent": False}, 409),
        ({"recording_enabled": False}, 409),
        ({"state": SessionState.PURGED}, 410),
    ],
)
async def test_refused_without_consent_or_after_purge(client, tmp_path, session, status) -> None:
    sid = await _session(**session)
    assert (await _put(client, sid)).status_code == status
    assert await _all(Recording, sid) == [] and _files(tmp_path) == []


async def test_a_supporters_yes_does_not_count_for_the_caller(client, tmp_path) -> None:
    sid = await _session(consent=None)
    async with failures.AsyncSessionLocal() as db:
        db.add(
            ConsentEvent(
                session_id=sid, role="support", accepted=True, consent_text_version="v2.0"
            )
        )
        await db.commit()
    assert (await _put(client, sid)).status_code == 409
    assert await _all(Recording, sid) == [] and _files(tmp_path) == []


async def test_bad_files(client, monkeypatch) -> None:
    sid = await _session()
    assert (await _put(client, uuid.uuid4())).status_code == 410
    assert (await _put(client, sid, data=b"no media here")).status_code == 422
    assert (await _put(client, sid, rec="..")).status_code in (404, 405, 422)
    monkeypatch.setattr(agent_voice.settings, "agent_voice_max_bytes", 50)
    assert (await _put(client, sid)).status_code == 413
    assert await _all(Recording, sid) == []


async def test_purge_deletes_the_voice(app, client, tmp_path) -> None:
    from app.deps import SupportTokenPayload, require_admin

    sid = await _session()
    await _put(client, sid)
    app.dependency_overrides[require_admin] = lambda: SupportTokenPayload(
        user_id="u", email="a@b.c", display_name="A", is_admin=True, hosted_domain=None
    )
    try:
        r = await client.delete(f"/v1/sessions/{sid}/data")
    finally:
        app.dependency_overrides.clear()
    assert r.status_code == 200, r.text
    assert _files(tmp_path) == [] and await _all(Recording, sid) == []
    assert (await _put(client, sid)).status_code == 410
    assert _files(tmp_path) == []


async def test_missing_voice_is_logged_and_a_late_file_clears_it(client) -> None:
    ended = {"state": SessionState.COMPLETED, "ended_at": NOW - timedelta(hours=1)}
    silent = await _session(**ended)
    recent = await _session(spoke=True, state=SessionState.COMPLETED, ended_at=NOW)
    unrecorded = await _session(spoke=True, recording_enabled=False, **ended)
    sid = await _session(spoke=True, **ended)
    await agent_voice.check_missing()
    await agent_voice.check_missing()
    for other in (silent, recent, unrecorded):
        assert await _all(SessionFailure, other) == []
    (row,) = await _all(SessionFailure, sid)
    assert row.failure_type == "recording_missing"
    assert row.detail == {"kind": "agent_voice", "role": "agent"}
    await _put(client, sid)
    assert await _all(SessionFailure, sid) == []
    await agent_voice.check_missing()
    assert await _all(SessionFailure, sid) == []


async def test_worker_report_replaces_missing(client) -> None:
    sid = await _session(
        spoke=True, state=SessionState.COMPLETED, ended_at=NOW - timedelta(hours=1)
    )
    r = await client.post(
        f"/v1/sessions/{sid}/failures",
        headers=SERVICE,
        json={
            "failures": [
                {
                    "client_failure_id": f"{REC}:upload",
                    "type": "recording_failed",
                    "occurred_at": NOW.isoformat(),
                    "detail": {"kind": "agent_voice", "role": "agent", "code": "upload_failed"},
                }
            ]
        },
    )
    assert r.status_code == 200
    await agent_voice.check_missing()
    assert [f.failure_type for f in await _all(SessionFailure, sid)] == ["recording_failed"]
    await _put(client, sid)
    assert await _all(SessionFailure, sid) == []


async def test_session_says_if_recording_is_allowed(client) -> None:
    for sid, expected in (
        (await _session(), True),
        (await _session(consent=None), False),
        (await _session(recording_enabled=False), False),
    ):
        r = await client.get(f"/v1/sessions/{sid}", headers=SERVICE)
        assert r.json()["recording_allowed"] is expected


async def test_composite_can_be_switched_off(app, monkeypatch) -> None:
    from livekit import api

    from app.models import SessionParticipant
    from app.routers.webhooks import _handle_track_published

    started: list[str] = []

    class Egress:
        async def start_participant_egress(self, request):
            started.append(request.identity)
            return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")

        async def start_room_composite_egress(self, request):
            started.append("composite")
            return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")

    app.state.lkapi.egress = Egress()
    request = type("Req", (), {"app": app})()
    for enabled in (True, False):
        monkeypatch.setattr(agent_voice.settings, "room_composite_enabled", enabled)
        started.clear()
        sid = await _session(
            caller_identity="caller-1", support_identity="support-1"
        )
        async with failures.AsyncSessionLocal() as db:
            for role in (ParticipantRole.CALLER, ParticipantRole.SUPPORT):
                db.add(
                    SessionParticipant(
                        session_id=sid,
                        role=role,
                        identity=f"{role.value}-1",
                        joined_at=NOW - timedelta(minutes=2),
                        left_at=NOW,
                    )
                )
            db.add(
                ConsentEvent(
                    session_id=sid, role="support", accepted=True, consent_text_version="v2.0"
                )
            )
            db.add(
                SessionParticipant(
                    session_id=sid,
                    role=ParticipantRole.AGENT,
                    identity="agent-1",
                    joined_at=NOW - timedelta(minutes=2),
                )
            )
            await db.commit()
        for identity in ("caller-1", "support-1"):
            await _handle_track_published(
                request,
                api.WebhookEvent(
                    event="track_published",
                    room=api.Room(name=room_name_for(sid)),
                    participant=api.ParticipantInfo(identity=identity),
                    track=api.TrackInfo(type=api.TrackType.AUDIO),
                ),
            )
        await recordings_started()
        assert ("composite" in started) is enabled
        async with failures.AsyncSessionLocal() as db:
            (await db.get(Session, sid)).ended_at = NOW
            await db.commit()
        await failures.check_finished_session(sid)
        assert await _all(SessionFailure, sid) == []
