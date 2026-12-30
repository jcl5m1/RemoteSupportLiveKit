"""Translation calls: the consent gate and the token (#2641)."""

from __future__ import annotations

import uuid

import pytest
from livekit.api.access_token import TokenVerifier
from sqlalchemy import select

import app.routers.translation as translation_module
from app.models import ConsentEvent
from app.services import consent

VERSION = consent.TRANSLATION.version
YES = {"accepted": True, "consent_text_version": VERSION}
NO = {"accepted": False, "consent_text_version": VERSION}
RECORDING_YES = {"accepted": True, "consent_text_version": consent.CONSENT_TEXT_VERSION}


class _Rooms:
    def __init__(self) -> None:
        self.created = []

    async def create_room(self, request):
        self.created.append(request)
        return request


@pytest.fixture
def rooms(app, monkeypatch):
    monkeypatch.setattr(translation_module.settings, "translation_calls_enabled", True)
    app.state.lkapi.room = _Rooms()
    return app.state.lkapi.room


def _url(call: str) -> str:
    return f"/v1/translation-calls/{call}/join"


async def _events(call: str) -> list[ConsentEvent]:
    async with consent.AsyncSessionLocal() as db:
        query = select(ConsentEvent).filter_by(call_id=f"tr_{call}").order_by(ConsentEvent.id)
        return list((await db.execute(query)).scalars())


def test_off_by_default():
    fields = type(translation_module.settings).model_fields
    assert fields["translation_calls_enabled"].default is False


async def test_disabled_gives_no_token(client, monkeypatch):
    monkeypatch.setattr(translation_module.settings, "translation_calls_enabled", False)
    resp = await client.post(_url("team"), json={"consent": YES})
    assert resp.status_code == 404


def test_text_is_true_for_translation_and_never_for_training():
    text = consent.TRANSLATION.text
    for words in ("translates", "other companies", "do not record", "do not save"):
        assert words in text
    assert "will be recorded" not in text
    assert VERSION != consent.CONSENT_TEXT_VERSION
    assert not consent.training_allowed([VERSION])


@pytest.mark.parametrize("answer", [None, RECORDING_YES, {**YES, "consent_text_version": ""}])
async def test_refused_without_a_yes_to_this_text(client, rooms, answer):
    """No answer, a "yes" to the recording text, or an empty version: no token,
    no room, no worker, nothing stored."""
    call = f"gate-{uuid.uuid4().hex[:8]}"
    resp = await client.post(
        _url(call), json={"display_name": "Bo"} | ({"consent": answer} if answer else {})
    )
    assert resp.status_code == 403
    error = resp.json()["error"]
    assert error["code"] == "consent_required"
    assert error["details"] == {
        "consent_text": consent.TRANSLATION.text,
        "consent_text_version": VERSION,
    }
    assert "recording" not in error["message"]
    assert "token" not in resp.text
    assert rooms.created == [] and await _events(call) == []


async def test_a_no_ends_the_attempt_and_is_stored(client, rooms):
    call = f"gate-{uuid.uuid4().hex[:8]}"
    resp = await client.post(_url(call), json={"display_name": "Bo", "consent": NO})
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "consent_declined"
    assert "recording" not in resp.json()["error"]["message"]
    assert rooms.created == []
    (event,) = await _events(call)
    assert event.accepted is False


async def test_each_person_is_asked_and_gets_a_microphone_token(client, rooms):
    call = f"gate-{uuid.uuid4().hex[:8]}"
    first = await client.post(_url(call), json={"display_name": "Ana", "consent": YES})
    assert first.status_code == 200, first.text
    # The first person's "yes" does not count for the second person.
    second = await client.post(_url(call), json={"display_name": "Li"})
    assert second.json()["error"]["code"] == "consent_required"
    second = await client.post(_url(call), json={"display_name": "Li", "consent": YES})

    creds = [r.json()["livekit"] for r in (first, second)]
    settings = translation_module.settings
    for c in creds:
        claims = TokenVerifier(settings.livekit_api_key, settings.livekit_api_secret).verify(
            c["token"]
        )
        assert claims.identity == c["identity"]
        assert claims.video.room == c["room_name"] == f"tr_{call}"
        assert claims.video.can_publish_sources == ["microphone"]
        assert not claims.video.room_admin
    events = await _events(call)
    assert [(e.identity, e.accepted, e.consent_text_version) for e in events] == [
        (c["identity"], True, VERSION) for c in creds
    ]
    # The worker comes with the room, without a session: it stores no transcript.
    for request in rooms.created:
        (agent,) = request.agents
        assert (agent.agent_name, agent.metadata) == ("translation-agent", "")


async def test_the_answer_does_not_count_for_an_open_call(client, rooms):
    call = f"gate-{uuid.uuid4().hex[:8]}"
    resp = await client.post(_url(call), json={"display_name": "Bo", "consent": YES})
    identity = resp.json()["livekit"]["identity"]
    assert await consent.call_versions(call, [identity]) == {}


async def test_bad_code(client, rooms):
    assert (await client.post(_url("a_b"), json={"consent": YES})).status_code == 400
