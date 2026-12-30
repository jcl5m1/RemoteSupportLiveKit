"""The recording-consent gate for every person and call type (#2619)."""

from __future__ import annotations

import json
import uuid

import pytest
from livekit import api
from sqlalchemy import select

import app.routers.calls as calls_module
from app.models import ConsentEvent, ParticipantRole, Recording, Session, SessionState
from app.services import call_recording, consent, egress
from app.services.consent import CONSENT_TEXT, CONSENT_TEXT_VERSION

from .test_calls import _FakeCallRoom
from .test_egress import _recording_session
from .test_sessions import _fake_support_verifier

YES = {"accepted": True, "consent_text_version": CONSENT_TEXT_VERSION}
NO = {"accepted": False, "consent_text_version": CONSENT_TEXT_VERSION}
OLD = {"accepted": True, "consent_text_version": "v1.0"}
SUPPORT = {"Authorization": "Bearer fake-support-token"}


@pytest.fixture
def open_calls(monkeypatch):
    monkeypatch.setattr(calls_module.settings, "open_calls_enabled", True)


async def _events(**where) -> list[ConsentEvent]:
    async with consent.AsyncSessionLocal() as db:
        query = select(ConsentEvent).filter_by(**where).order_by(ConsentEvent.id)
        return list((await db.execute(query)).scalars())


async def _new_session(client) -> tuple[str, str, str]:
    data = (
        await client.post(
            "/v1/sessions", json={"device_id": f"d-{uuid.uuid4()}", "display_name": "Sam"}
        )
    ).json()
    return data["session_id"], data["join_code"], data["caller_session_token"]


def test_text_names_every_purpose_and_version_is_for_training():
    for word in ("recorded", "video", "audio", "transcript", "feedback", "train", "AI models"):
        assert word in CONSENT_TEXT
    assert consent.training_allowed([CONSENT_TEXT_VERSION])
    assert not consent.training_allowed(["v1.0"])
    assert not consent.training_allowed([CONSENT_TEXT_VERSION, "v1.0"])
    assert not consent.training_allowed([CONSENT_TEXT_VERSION, None])
    assert not consent.training_allowed([])


@pytest.mark.parametrize("recording", [True, False])
@pytest.mark.parametrize("answer", [None, OLD, {**YES, "consent_text_version": ""}])
async def test_open_call_refuses_without_current_consent(
    client, open_calls, monkeypatch, answer, recording
):
    """Old apps, direct API calls and an outdated text get no token."""
    monkeypatch.setattr(calls_module.settings, "open_call_recording_enabled", recording)
    body = {"display_name": "Old App"} | ({"consent": answer} if answer else {})
    resp = await client.post("/v1/calls/gate-a/join", json=body)
    assert resp.status_code == 403
    error = resp.json()["error"]
    assert error["code"] == "consent_required"
    assert "update the app" in error["message"]
    assert error["details"] == consent.prompt()
    assert "token" not in resp.text


async def test_open_call_stores_yes_and_no(client, open_calls):
    call = f"gate-{uuid.uuid4().hex[:8]}"
    resp = await client.post(f"/v1/calls/{call}/join", json={"display_name": "Bo", "consent": NO})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "consent_declined"
    resp = await client.post(f"/v1/calls/{call}/join", json={"display_name": "Bo", "consent": YES})
    assert resp.status_code == 200
    no, yes = await _events(call_id=call)
    assert (no.accepted, yes.accepted) == (False, True)
    assert yes.identity == resp.json()["livekit"]["identity"]
    assert (yes.role, yes.display_name, yes.consent_text_version) == ("guest", "Bo", "v2.0")
    assert yes.occurred_at is not None


async def test_open_call_info_has_the_question(client, open_calls):
    info = (await client.get("/v1/calls/gate-b")).json()
    assert info["consent_required"] is True
    assert info["consent_text"] == CONSENT_TEXT


async def test_open_call_records_only_people_who_agreed(app, open_calls):
    """A participant with a token but no stored answer is never recorded."""
    fake = _FakeCallRoom()
    lkapi = type("LK", (), {"room": fake, "egress": fake})()
    call = f"gate-{uuid.uuid4().hex[:8]}"
    fake.publish("guest-yes", "TR_1", video=True)
    fake.publish("guest-none", "TR_2", video=True)
    fake.publish("guest-no", "TR_3", video=True)
    async with consent.AsyncSessionLocal() as db:
        for identity, accepted in (("guest-yes", True), ("guest-no", False)):
            db.add(
                ConsentEvent(
                    call_id=call,
                    role="guest",
                    identity=identity,
                    accepted=accepted,
                    consent_text_version="v2.0",
                )
            )
        await db.commit()
    fake.metadata = json.dumps({"recording": True})
    await call_recording.reconcile(lkapi, call, f"call_{call}")
    assert fake.recorded() == {"guest-yes"}
    assert json.loads(fake.metadata)["no_consent"] == 2


async def test_record_button_needs_consent_of_the_person(client, app, open_calls, monkeypatch):
    from app.services.livekit_tokens import build_guest_token

    monkeypatch.setattr(calls_module.settings, "open_call_recording_enabled", True)
    fake = _FakeCallRoom()
    app.state.lkapi.room = app.state.lkapi.egress = fake
    token = build_guest_token(
        room_name="call_gate-c", identity="guest-old-1", display_name="Old", ttl_seconds=60
    )
    resp = await client.post(
        "/v1/calls/gate-c/recording/start", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "consent_required"
    assert fake.metadata == ""


@pytest.mark.parametrize("answer", [None, OLD])
async def test_supporter_is_refused_without_current_consent(client, monkeypatch, answer):
    _fake_support_verifier(monkeypatch)
    session_id, code, _ = await _new_session(client)
    body = {"join_code": code} | ({"consent": answer} if answer else {})
    resp = await client.post("/v1/sessions/join", json=body, headers=SUPPORT)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "consent_required"
    async with consent.AsyncSessionLocal() as db:
        session = await db.get(Session, uuid.UUID(session_id))
        assert session.support_identity is None and session.state == SessionState.PENDING


async def test_supporter_no_then_yes(client, monkeypatch):
    _fake_support_verifier(monkeypatch)
    session_id, code, _ = await _new_session(client)
    resp = await client.post(
        "/v1/sessions/join", json={"join_code": code, "consent": NO}, headers=SUPPORT
    )
    assert resp.json()["error"]["code"] == "consent_declined"
    resp = await client.post(
        "/v1/sessions/join", json={"join_code": code, "consent": YES}, headers=SUPPORT
    )
    assert resp.status_code == 200
    events = await _events(session_id=uuid.UUID(session_id), role="support")
    assert [e.accepted for e in events] == [False, True]


async def test_caller_old_text_version_is_refused(client):
    session_id, _, token = await _new_session(client)
    auth = {"Authorization": f"Bearer {token}"}
    resp = await client.post(f"/v1/sessions/{session_id}/consent", json=OLD, headers=auth)
    assert resp.json()["error"]["code"] == "consent_required"
    assert await _events(session_id=uuid.UUID(session_id)) == []


async def test_refresh_gives_no_token_before_or_after_a_no(client):
    session_id, _, token = await _new_session(client)
    auth = {"Authorization": f"Bearer {token}"}
    url = f"/v1/sessions/{session_id}"
    assert (await client.post(f"{url}/token/refresh", headers=auth)).status_code == 403
    await client.post(f"{url}/consent", json=NO, headers=auth)
    assert (await client.post(f"{url}/token/refresh", headers=auth)).status_code == 403


async def test_a_no_stays_a_no_when_the_supporter_joined_first(client, monkeypatch):
    """The early supporter makes the session active; the caller's "no" still ends
    it, and a repeated request must not turn into a token."""
    _fake_support_verifier(monkeypatch)
    session_id, code, token = await _new_session(client)
    auth = {"Authorization": f"Bearer {token}"}
    await client.post(
        "/v1/sessions/join", json={"join_code": code, "consent": YES}, headers=SUPPORT
    )
    url = f"/v1/sessions/{session_id}/consent"
    assert (await client.post(url, json=NO, headers=auth)).json()["livekit"] is None
    async with consent.AsyncSessionLocal() as db:
        session = await db.get(Session, uuid.UUID(session_id))
        assert session.state == SessionState.CONSENT_DECLINED
        session.state = SessionState.ACTIVE  # e.g. a late room_started webhook
        await db.commit()
    again = (await client.post(url, json=YES, headers=auth)).json()
    assert again["accepted"] is False and again["livekit"] is None


class _Egress:
    def __init__(self) -> None:
        self.started: list[str] = []

    async def start_participant_egress(self, request):
        self.started.append(request.identity)
        return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:12]}")

    async def start_room_composite_egress(self, request):
        self.started.append("composite")
        return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:12]}")


async def test_session_recording_needs_a_yes_per_person(app):
    session_id = await _recording_session(
        consent=("caller",), caller_identity="caller-1", support_identity="support-1"
    )
    fake = _Egress()
    lkapi = type("LK", (), {"egress": fake})()
    async with egress.AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
    caller, support = ParticipantRole.CALLER, ParticipantRole.SUPPORT
    assert await egress.start_participant_egress(lkapi, session, caller, "caller-1")
    assert await egress.start_participant_egress(lkapi, session, support, "support-1") is None
    assert await egress.start_room_composite_egress(lkapi, session) is None
    assert fake.started == ["caller-1"]
    async with egress.AsyncSessionLocal() as db:
        rows = (
            await db.execute(select(Recording).where(Recording.session_id == session_id))
        ).scalars().all()
    assert [r.consent_text_version for r in rows] == ["v2.0"]


async def test_session_export_says_if_training_is_allowed(app):
    """session.json carries every answer; one old or missing answer blocks training."""
    from app.models import SessionParticipant
    from app.services import transcripts

    class _GCS:
        files: dict[str, str] = {}

        def bucket(self, name):
            return self

        def blob(self, path):
            put = self.files.__setitem__
            return type(
                "B", (), {"upload_from_string": lambda _s, data, content_type: put(path, data)}
            )()

    async def export(roles: tuple[str, ...], version: str) -> dict:
        session_id = await _recording_session(consent=())
        gcs = _GCS()
        async with egress.AsyncSessionLocal() as db:
            for role in (ParticipantRole.CALLER, ParticipantRole.SUPPORT, ParticipantRole.AGENT):
                db.add(SessionParticipant(session_id=session_id, role=role, identity=role.value))
            for role in roles:
                db.add(
                    ConsentEvent(
                        session_id=session_id,
                        role=role,
                        accepted=True,
                        consent_text_version=version,
                    )
                )
            await db.commit()
            session = await db.get(Session, session_id)
            await transcripts.export_transcript(db, gcs, session)
        return json.loads(gcs.files[f"sessions/{session_id}/session.json"])

    both = await export(("caller", "support"), "v2.0")
    assert both["training_allowed"] is True and len(both["consents"]) == 2
    assert (await export(("caller", "support"), "v1.0"))["training_allowed"] is False
    assert (await export(("caller",), "v2.0"))["training_allowed"] is False
