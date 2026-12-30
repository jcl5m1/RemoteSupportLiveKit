"""Names, and supporters without sign-in: the protections of #2624."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlalchemy import func, select, update

import app.routers.calls as calls_module
from app.models import (
    ConsentEvent,
    JoinAlarm,
    JoinFailure,
    Session,
    SessionParticipant,
    SessionState,
)
from app.services import join_guard
from app.services.consent import CONSENT_TEXT_VERSION
from app.services.names import clean_name

from .conftest import recordings_started
from .test_sessions import _fake_support_verifier

YES = {"accepted": True, "consent_text_version": CONSENT_TEXT_VERSION}
NO = {"accepted": False, "consent_text_version": CONSENT_TEXT_VERSION}
SIGNED_IN = {"Authorization": "Bearer fake-support-token"}
JOIN = "/v1/sessions/join"


def _from(ip: str) -> dict[str, str]:
    return {"X-Forwarded-For": ip}


async def _call(client, *, consent: bool = True, name: str = "Sam") -> dict:
    """A caller who waits in the call for a supporter."""
    device = f"d-{uuid.uuid4()}"
    created = await client.post(
        "/v1/sessions",
        json={"device_id": device, "display_name": name},
        headers=_from(f"10.9.{uuid.uuid4().int % 250}.{uuid.uuid4().int % 250}"),
    )
    data = created.json()
    if consent:
        resp = await client.post(
            f"/v1/sessions/{data['session_id']}/consent",
            json=YES,
            headers={"Authorization": f"Bearer {data['caller_session_token']}"},
        )
        data["caller_livekit"] = resp.json()["livekit"]
    return data


async def _join(client, code: str, ip: str = "198.51.100.1", **body):
    body = {"display_name": "Dana", "consent": YES} | body
    return await client.post(JOIN, json={"join_code": code, **body}, headers=_from(ip))


async def _wrong(client, count: int, ip: str = "198.51.100.1", code: str = "ZZZZZZ"):
    return [await _join(client, code, ip) for _ in range(count)]


def _code(resp) -> str:
    return resp.json()["error"]["code"]


def _claims(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


async def _age_failures(by: timedelta) -> None:
    async with join_guard.AsyncSessionLocal() as db:
        await db.execute(update(JoinFailure).values(occurred_at=JoinFailure.occurred_at - by))
        await db.commit()


async def _rows(model, *where) -> list:
    async with join_guard.AsyncSessionLocal() as db:
        return list((await db.execute(select(model).where(*where))).scalars())


# --- names ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("  Ana   María ", "Ana María"),
        ("李雷", "李雷"),
        ("Zoë\r\nBCC: x", "Zoë BCC: x"),
        ("a\x00b\x1b[31m", "a b [31m"),
        ("‮gro.live‬", "gro.live"),  # direction override
        ("D​an﻿a", "Dana"),  # zero-width characters
        ("می‌خواهم", "می‌خواهم"),  # Persian needs the non-joiner
        ("Dana\ud800", "Dana"),
        ("x" * 500, "x" * 64),
        ("<b>Bo</b>", "<b>Bo</b>"),  # text stays text; the pages escape it
        *((bad, None) for bad in (None, "", "   ", "‌‍", "---", "\x00")),
    ],
)
def test_clean_name(raw, name):
    assert clean_name(raw) == name


@pytest.mark.parametrize("name", [None, "", "  ", "​", "...", "Guest"])
async def test_every_call_type_needs_a_name(client, monkeypatch, name):
    monkeypatch.setattr(calls_module.settings, "open_calls_enabled", True)
    code = (await _call(client))["join_code"]
    for resp in (
        await client.post("/v1/calls/team-a/join", json={"display_name": name, "consent": YES}),
        await client.post("/v1/sessions", json={"device_id": "d", "display_name": name}),
        await _join(client, code, display_name=name),
    ):
        assert resp.status_code == 400
        assert _code(resp) == "name_required"
    # The code is not used up, and this is not a wrong code.
    assert await _rows(JoinFailure) == []
    assert (await _join(client, code)).status_code == 200


async def test_names_are_saved_and_shown(client, monkeypatch):
    call = await _call(client, name=" Sam\nSmith ")
    assert _claims(call["caller_livekit"]["token"])["name"] == "Sam Smith"
    data = (await _join(client, call["join_code"], display_name="Dana‮")).json()
    assert data["caller_display_name"] == "Sam Smith"
    claims = _claims(data["livekit"]["token"])
    assert claims["name"] == "Dana"
    assert claims["attributes"]["verified"] == "false"
    # Only the server can change the name and the mark.
    assert not claims["video"].get("canUpdateOwnMetadata")
    assert not claims["video"].get("roomAdmin")

    session_id = uuid.UUID(call["session_id"])
    (person,) = await _rows(SessionParticipant, SessionParticipant.session_id == session_id)
    assert (person.display_name, person.verified) == ("Dana", False)
    answers = await _rows(ConsentEvent, ConsentEvent.session_id == session_id)
    assert {(a.role, a.display_name) for a in answers} == {
        ("caller", "Sam Smith"),
        ("support", "Dana"),
    }


@pytest.mark.parametrize(
    "name",
    ["Dana (verified)", "VERIFIED Dana", "Dana v.e.r.i.f.i.e.d", "Dana ｖｅｒｉｆｉｅｄ",
     "Veryfied D", "Dana ᴠᴇʀɪꜰɪᴇᴅ", "ver\u0131f\u0131ed Dana", "V e r i f i e d", "Veri fied",
     "Dana official operator", "Dana v\u0435rified", "Dana from Google",
     "Dana, signed in", "Dana Support"],
)
async def test_a_name_cannot_claim_to_be_verified(client, name):
    code = (await _call(client))["join_code"]
    resp = await _join(client, code, display_name=name)
    assert (resp.status_code, _code(resp)) == (400, "name_not_allowed")


@pytest.mark.parametrize(
    "name", ["Oliver Ifill", "Oliver Ifeanyi", "Vera Finn", "Zoë Müller", "Иван Петров", "李雷",
             "J. R. R. Tolkien", "Everitt Severin"]
)
async def test_real_names_are_not_refused(client, name):
    code = (await _call(client))["join_code"]
    assert (await _join(client, code, display_name=name)).status_code == 200


async def test_signed_in_supporter_of_an_old_app_uses_the_account_name(client, monkeypatch):
    _fake_support_verifier(monkeypatch)
    code = (await _call(client))["join_code"]
    resp = await client.post(JOIN, json={"join_code": code, "consent": YES}, headers=SIGNED_IN)
    assert resp.json()["verified"] is True
    claims = _claims(resp.json()["livekit"]["token"])
    assert (claims["name"], claims["attributes"]["verified"]) == ("Dana", "true")


# --- protection 4: wrong tries of one address ----------------------------


async def test_address_gets_ten_wrong_tries_in_an_hour(client):
    code = (await _call(client))["join_code"]
    for resp in await _wrong(client, 10):
        assert _code(resp) == "code_not_found"
    resp = await _join(client, code)  # also the right code is refused now
    assert (resp.status_code, _code(resp)) == (429, "too_many_wrong_codes")
    # Not a clock hour: 59 minutes later the tries still count.
    await _age_failures(timedelta(minutes=59))
    assert _code(await _join(client, code)) == "too_many_wrong_codes"
    await _age_failures(timedelta(minutes=2))
    assert (await _join(client, code)).status_code == 200


async def test_nine_wrong_tries_then_the_right_code(client):
    code = (await _call(client))["join_code"]
    await _wrong(client, 9)
    assert (await _join(client, code)).status_code == 200


async def test_other_address_is_not_blocked(client):
    code = (await _call(client))["join_code"]
    await _wrong(client, 11)
    assert (await _join(client, code, "198.51.100.2")).status_code == 200


async def test_requests_at_the_same_time_cannot_pass_the_limit(client):
    answers = await asyncio.gather(
        *(_join(client, "ZZZZZZ") for _ in range(30))
    )
    codes = [_code(a) for a in answers]
    assert codes.count("code_not_found") == 10
    assert codes.count("too_many_wrong_codes") == 20


async def test_a_sent_header_does_not_change_the_address(client):
    """Only the last entry comes from our proxy; the others come from the client."""
    for i in range(10):
        await _join(client, "ZZZZZZ", f"203.0.113.{i}, 198.51.100.1")
    resp = await _join(client, "ZZZZZZ", "8.8.8.8, 198.51.100.1")
    assert _code(resp) == "too_many_wrong_codes"
    assert {f.address for f in await _rows(JoinFailure)} == {"198.51.100.1"}


async def test_one_ipv6_network_is_one_address(client):
    for i in range(10):
        await _join(client, "ZZZZZZ", f"2001:db8:1:2::{i + 1:x}")
    assert _code(await _join(client, "ZZZZZZ", "2001:db8:1:2:ffff::9")) == "too_many_wrong_codes"
    assert _code(await _join(client, "ZZZZZZ", "2001:db8:1:3::1")) == "code_not_found"


async def test_wrong_tries_without_consent_or_with_odd_codes_count(client):
    for code in ("ZZZZZZ", "", "A", "Z" * 50, "\x00' OR 1=1"):
        resp = await client.post(JOIN, json={"join_code": code, "display_name": "Eve"})
        assert _code(resp) == "code_not_found"
    assert len(await _rows(JoinFailure)) == 5


# --- protection 1: wrong tries of all addresses --------------------------


@pytest.fixture
def alarm_at_six(monkeypatch):
    monkeypatch.setattr(join_guard.settings, "join_max_wrong_total", 6)


async def test_alarm_needs_sign_in_until_the_count_is_normal(
    client, monkeypatch, alarm_at_six, caplog
):
    _fake_support_verifier(monkeypatch)
    call, other = await _call(client), await _call(client)
    config = "/v1/sessions/public-config"
    for i in range(5):
        await _wrong(client, 1, f"198.51.100.{i}")
    assert (await client.get(config)).json()["join_without_sign_in"] is True
    with caplog.at_level(logging.ERROR, logger="remote-support-backend"):
        await _wrong(client, 1, "198.51.100.77")
    assert "join_alarm" in caplog.text
    assert (await client.get(config)).json()["join_without_sign_in"] is False

    # Without sign-in: refused, from every address, and the code stays valid.
    resp = await _join(client, call["join_code"], "203.0.113.200")
    assert (resp.status_code, _code(resp)) == (403, "sign_in_required")
    # Refused requests do not count: an attacker cannot keep the alarm on.
    assert len(await _rows(JoinFailure)) == 6
    # Signed in: never refused.
    body = {"join_code": call["join_code"], "consent": YES}
    assert (await client.post(JOIN, json=body, headers=SIGNED_IN)).status_code == 200

    # A little below the limit is not normal yet.
    async with join_guard.AsyncSessionLocal() as db:
        newest = (await db.execute(select(func.max(JoinFailure.id)))).scalar_one()
        await db.execute(
            update(JoinFailure)
            .where(JoinFailure.id > newest - 2)
            .values(occurred_at=datetime.now(UTC) - timedelta(minutes=61))
        )
        await db.commit()
    assert _code(await _join(client, other["join_code"], "203.0.113.200")) == "sign_in_required"
    await _age_failures(timedelta(minutes=61))
    assert (await _join(client, other["join_code"], "203.0.113.200")).status_code == 200
    (alarm,) = await _rows(JoinAlarm)
    assert alarm.wrong_tries == 6 and alarm.cleared_at is not None


async def test_wrong_codes_of_signed_in_supporters_count_for_the_alarm(
    client, monkeypatch, alarm_at_six
):
    _fake_support_verifier(monkeypatch)
    for _ in range(6):
        resp = await client.post(JOIN, json={"join_code": "ZZZZZZ"}, headers=SIGNED_IN)
        assert _code(resp) == "code_not_found"
    assert await join_guard.sign_in_required()


async def test_signed_in_supporter_joins_from_a_blocked_address(client, monkeypatch):
    _fake_support_verifier(monkeypatch)
    code = (await _call(client))["join_code"]
    for _ in range(105):  # also above the 100 requests per hour
        await _join(client, "ZZZZZZ")
    body = {"join_code": code, "consent": YES}
    headers = SIGNED_IN | _from("198.51.100.1")
    assert (await client.post(JOIN, json=body, headers=headers)).status_code == 200


async def test_counts_are_in_the_database(client, app, alarm_at_six):
    """A new app instance sees the same counts."""
    import httpx

    from app.main import create_app

    code = (await _call(client))["join_code"]
    for i in range(6):
        await _wrong(client, 1, f"198.51.100.{i}")
    new_app = create_app()
    new_app.state.lkapi = app.state.lkapi
    transport = httpx.ASGITransport(app=new_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as restarted:
        assert _code(await _join(restarted, code)) == "sign_in_required"


# --- protection 2: single use --------------------------------------------


async def test_the_first_supporter_uses_up_the_code(client, monkeypatch):
    _fake_support_verifier(monkeypatch)
    code = (await _call(client))["join_code"]
    assert (await _join(client, code)).status_code == 200
    assert _code(await _join(client, code, "198.51.100.2")) == "role_occupied"
    body = {"join_code": code, "consent": YES}
    assert _code(await client.post(JOIN, json=body, headers=SIGNED_IN)) == "role_occupied"
    assert len(await _rows(JoinFailure)) == 2  # a used code is a wrong code


async def test_two_supporters_at_the_same_time(client, monkeypatch):
    """Both pass the look-up before one of them takes the call."""
    both_looked_up = asyncio.Barrier(2)
    look_up = join_guard.look_up

    async def slow_look_up(*args, **kwargs):
        session_id = await look_up(*args, **kwargs)
        await both_looked_up.wait()
        return session_id

    monkeypatch.setattr(join_guard, "look_up", slow_look_up)
    for _ in range(5):
        call = await _call(client)
        answers = await asyncio.gather(
            _join(client, call["join_code"], "198.51.100.1", display_name="Ann"),
            _join(client, call["join_code"], "198.51.100.2", display_name="Bob"),
        )
        assert sorted(a.status_code for a in answers) == [200, 409]
        winner = next(a.json() for a in answers if a.status_code == 200)
        assert "token" not in next(a.text for a in answers if a.status_code == 409)
        session_id = uuid.UUID(call["session_id"])
        (person,) = await _rows(SessionParticipant, SessionParticipant.session_id == session_id)
        assert person.identity == winner["livekit"]["identity"]


async def test_refused_consent_and_a_livekit_error_keep_the_code(client, app, monkeypatch):
    code = (await _call(client))["join_code"]
    assert _code(await _join(client, code, consent=None)) == "consent_required"
    assert _code(await _join(client, code, consent=NO)) == "consent_declined"

    async def broken(_request):
        raise RuntimeError("LiveKit is down")

    with monkeypatch.context() as m:
        m.setattr(app.state.lkapi.room, "list_participants", broken)
        with pytest.raises(RuntimeError):
            await _join(client, code)
    assert (await _join(client, code)).status_code == 200

    # A signed-in supporter who joins early: the join makes the room.
    _fake_support_verifier(monkeypatch)
    body = {"join_code": (await _call(client, consent=False))["join_code"], "consent": YES}
    with monkeypatch.context() as m:
        m.setattr(app.state.lkapi.room, "create_room", broken)
        with pytest.raises(RuntimeError):
            await client.post(JOIN, json=body, headers=SIGNED_IN)
    assert (await client.post(JOIN, json=body, headers=SIGNED_IN)).status_code == 200


async def test_the_supporter_is_in_when_only_the_metadata_fails(client, app, monkeypatch):
    """The join is stored first. LiveKit gets no database lock to wait for."""
    call = await _call(client)

    async def slow_then_broken(_request):
        async with join_guard.AsyncSessionLocal() as db:
            row = await db.execute(
                select(Session.support_identity)
                .where(Session.id == uuid.UUID(call["session_id"]))
                .with_for_update(nowait=True)
            )
            assert row.scalar_one() is not None  # committed, and nobody holds the row
        asked.append(True)
        raise RuntimeError("LiveKit is down")

    asked: list[bool] = []
    monkeypatch.setattr(app.state.lkapi.room, "update_room_metadata", slow_then_broken)
    assert (await _join(client, call["join_code"])).status_code == 200
    assert asked == [True]


SECRET = "s" * 43


async def test_the_same_device_can_send_the_join_again(client):
    """The answer got lost: the same secret gives the same person, and no wrong try."""
    call = await _call(client)
    first = (await _join(client, call["join_code"], device_secret=SECRET)).json()
    assert first["support_session_token"] == SECRET
    again = await _join(client, call["join_code"], display_name="Other", device_secret=SECRET)
    assert again.status_code == 200
    assert again.json()["livekit"]["identity"] == first["livekit"]["identity"]
    claims = _claims(again.json()["livekit"]["token"])
    assert (claims["name"], claims["attributes"]["verified"]) == ("Dana", "false")
    assert await _rows(JoinFailure) == []
    session_id = uuid.UUID(call["session_id"])
    assert len(await _rows(SessionParticipant, SessionParticipant.session_id == session_id)) == 1

    for other in ({}, {"device_secret": "x" * 43}):
        resp = await _join(client, call["join_code"], **other)
        assert (resp.status_code, _code(resp)) == (409, "role_occupied")
    assert (await _join(client, call["join_code"], device_secret="short")).status_code == 422

    await client.post(
        f"/v1/sessions/{call['session_id']}/end", headers={"X-Service-Key": "ci-service-key"}
    )
    assert (await _join(client, call["join_code"], device_secret=SECRET)).status_code == 404


async def test_a_repeated_join_does_not_change_the_kind_of_supporter(client, monkeypatch):
    """The secret of a signed-in supporter gives nothing without the sign-in."""
    _fake_support_verifier(monkeypatch)
    code = (await _call(client))["join_code"]
    body = {"join_code": code, "consent": YES, "device_secret": SECRET}
    assert (await client.post(JOIN, json=body, headers=SIGNED_IN)).status_code == 200
    assert (await client.post(JOIN, json=body, headers=SIGNED_IN)).status_code == 200
    assert _code(await _join(client, code, device_secret=SECRET)) == "role_occupied"


async def test_only_the_device_of_the_supporter_can_reconnect(client):
    call = await _call(client)
    joined = (await _join(client, call["join_code"])).json()
    url = f"/v1/sessions/{call['session_id']}/support/reconnect"
    token = joined["support_session_token"]

    resp = await client.post(url, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["identity"] == joined["livekit"]["identity"]
    claims = _claims(resp.json()["token"])
    assert (claims["name"], claims["attributes"]["verified"]) == ("Dana", "false")

    other = await _call(client)
    await _join(client, other["join_code"])
    for bad_url, bad in (
        (url, ""),
        (url, "x"),
        (url, call["caller_session_token"]),
        (f"/v1/sessions/{other['session_id']}/support/reconnect", token),
        (f"/v1/sessions/{uuid.uuid4()}/support/reconnect", token),
    ):
        resp = await client.post(bad_url, headers={"Authorization": f"Bearer {bad}"})
        assert resp.status_code == 401
    # Only the hash is stored.
    (session,) = await _rows(Session, Session.id == uuid.UUID(call["session_id"]))
    assert token not in (session.support_token_hash or "")

    await client.post(
        f"/v1/sessions/{call['session_id']}/end",
        headers={"Authorization": f"Bearer {call['caller_session_token']}"},
    )
    resp = await client.post(url, headers={"Authorization": f"Bearer {token}"})
    assert (resp.status_code, _code(resp)) == (410, "call_ended")


async def test_the_private_token_opens_nothing_else(client):
    call = await _call(client)
    joined = (await _join(client, call["join_code"])).json()
    session = f"/v1/sessions/{call['session_id']}"
    for auth in (joined["support_session_token"], joined["livekit"]["token"]):
        headers = {"Authorization": f"Bearer {auth}"}
        for method, path, body in (
            ("GET", session, None),
            ("GET", f"{session}/recordings", None),
            ("GET", f"{session}/transcript", None),
            ("GET", "/v1/admin/failures", None),
            ("GET", "/v1/calls/team-a/recordings", None),
            ("POST", f"{session}/agent", {"enabled": False}),
            ("POST", f"{session}/agent/mode", {"mode": "SOLO"}),
            ("POST", f"{session}/end", None),
            ("POST", f"{session}/token/refresh", None),
            ("DELETE", f"{session}/data", None),
            ("POST", JOIN, {"session_id": call["session_id"], "display_name": "Dana"}),
        ):
            resp = await client.request(method, path, json=body, headers=headers)
            assert resp.status_code in (401, 403), (method, path, resp.status_code)


# --- protection 3: the caller hears who joins ----------------------------


@pytest.mark.parametrize("people", [(), ("{caller}",), ("agent-AJ_1",), ("caller-x", "agent-1")])
async def test_nobody_joins_unheard(client, app, monkeypatch, people):
    _fake_support_verifier(monkeypatch)
    call = await _call(client)
    code, caller = call["join_code"], call["caller_livekit"]["identity"]
    people = tuple(p.format(caller=caller) for p in people)
    monkeypatch.setattr(app.state.lkapi.room, "people", people, raising=False)
    resp = await _join(client, code)
    assert (resp.status_code, _code(resp)) == (409, "caller_not_ready")
    assert await _rows(JoinFailure) == []
    # A signed-in supporter can join; so could they before.
    body = {"join_code": code, "consent": YES}
    assert (await client.post(JOIN, json=body, headers=SIGNED_IN)).status_code == 200


async def _webhook(app, event: str, call: dict, identity: str = "") -> None:
    """Run the handler of a LiveKit webhook (its signature has its own tests)."""
    from types import SimpleNamespace

    from app.routers import webhooks

    await webhooks._dispatch(
        SimpleNamespace(app=app),
        SimpleNamespace(
            event=event,
            room=SimpleNamespace(name=call["caller_livekit"]["room_name"], sid="RM_1"),
            participant=SimpleNamespace(identity=identity, name="Dana"),
        ),
    )


async def test_an_ended_call_stays_ended(client, app, monkeypatch):
    """A person with an old room token can make LiveKit create the room again."""
    call = await _call(client)
    joined = (await _join(client, call["join_code"])).json()
    states: list[SessionState] = []

    async def delete_room(request):
        (session,) = await _rows(Session, Session.id == uuid.UUID(call["session_id"]))
        states.append(session.state)

    monkeypatch.setattr(app.state.lkapi.room, "delete_room", delete_room)
    await client.post(
        f"/v1/sessions/{call['session_id']}/end", headers={"X-Service-Key": "ci-service-key"}
    )
    await _webhook(app, "room_started", call)
    # The state is stored before the room closes, and the new room closes too.
    assert states == [SessionState.COMPLETED] * 2
    resp = await client.post(
        f"/v1/sessions/{call['session_id']}/support/reconnect",
        headers={"Authorization": f"Bearer {joined['support_session_token']}"},
    )
    assert (resp.status_code, _code(resp)) == (410, "call_ended")


async def test_many_requests_with_a_right_code_do_not_hold_the_database(
    client, app, monkeypatch
):
    """LiveKit answers slowly: no database connection waits for it."""
    call = await _call(client)
    waiting = 0
    most = 0
    ask = app.state.lkapi.room.list_participants

    async def slow(request):
        nonlocal waiting, most
        async with join_guard.AsyncSessionLocal() as db:
            row = await db.execute(
                select(Session.id)
                .where(Session.id == uuid.UUID(call["session_id"]))
                .with_for_update(read=True, nowait=True)
            )
            assert row.scalar_one()  # nobody holds the row
        waiting += 1
        most = max(most, waiting)
        await asyncio.sleep(0.2)
        waiting -= 1
        return await ask(request)

    monkeypatch.setattr(app.state.lkapi.room, "list_participants", slow)
    answers = await asyncio.gather(
        *(_join(client, call["join_code"], consent=None) for _ in range(30))
    )
    codes = [_code(a) for a in answers]
    assert codes.count("consent_required") == 20 and codes.count("rate_limit") == 10
    assert most > 1  # they do not wait for each other


async def test_no_sound_before_the_notice(client, app, monkeypatch):
    """Without sign-in, the room token permits only listening. The agent permits
    the rest after the notice (agent/tests/test_join_notice.py)."""
    _fake_support_verifier(monkeypatch)
    call = await _call(client)
    joined = (await _join(client, call["join_code"])).json()
    # The agent is gone for a moment: the device can come back, and is silent.
    monkeypatch.setattr(app.state.lkapi.room, "people", (), raising=False)
    again = await client.post(
        f"/v1/sessions/{call['session_id']}/support/reconnect",
        headers={"Authorization": f"Bearer {joined['support_session_token']}"},
    )
    for token in (joined["livekit"]["token"], again.json()["token"]):
        video = _claims(token)["video"]
        assert video["canPublish"] is False and video["canPublishData"] is False
        assert video["canSubscribe"] is True
    monkeypatch.setattr(app.state.lkapi.room, "people", None)
    body = {"join_code": (await _call(client))["join_code"], "consent": YES}
    signed_in = (await client.post(JOIN, json=body, headers=SIGNED_IN)).json()
    assert _claims(signed_in["livekit"]["token"])["video"]["canPublish"] is True
    assert _claims(call["caller_livekit"]["token"])["video"]["canPublish"] is True


@pytest.mark.parametrize("agent_there", [True, False])
async def test_a_supporter_who_comes_back_without_an_agent_is_silent(
    client, app, monkeypatch, agent_there
):
    """The token from LiveKit can have the permission of an earlier notice."""
    call = await _call(client)
    identity = (await _join(client, call["join_code"])).json()["livekit"]["identity"]
    changes: list[tuple[str, bool, bool]] = []

    async def update_participant(request):
        right = request.permission
        changes.append((request.identity, right.can_publish, right.can_publish_data))
        raise RuntimeError("not found")  # must not break the webhook

    room = app.state.lkapi.room
    monkeypatch.setattr(room, "update_participant", update_participant, raising=False)
    people = (call["caller_livekit"]["identity"], identity)
    monkeypatch.setattr(room, "people", (*people, "agent-1") if agent_there else people)
    await _webhook(app, "participant_joined", call, identity)
    # With an agent, only the agent decides: a late webhook must not silence a
    # person whom it already permitted.
    assert changes == ([] if agent_there else [(identity, False, False)])
    await _webhook(app, "participant_joined", call, call["caller_livekit"]["identity"])
    assert len(changes) == (0 if agent_there else 1)


async def test_reconnect_has_a_limit(client):
    call = await _call(client)
    token = (await _join(client, call["join_code"])).json()["support_session_token"]
    url = f"/v1/sessions/{call['session_id']}/support/reconnect"
    for _ in range(15):  # other people cannot use up the limit
        resp = await client.post(url, headers={"Authorization": "Bearer x"})
        assert resp.status_code == 401
    auth = {"Authorization": f"Bearer {token}"}
    codes = [(await client.post(url, headers=auth)).status_code for _ in range(11)]
    assert codes == [200] * 10 + [429]


async def test_a_reconnect_uses_one_database_connection(client, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.routers import sessions
    from app.services import consent, rate_limit

    from .conftest import TEST_DATABASE_URL

    call = await _call(client)
    token = (await _join(client, call["join_code"])).json()["support_session_token"]
    engine = create_async_engine(
        TEST_DATABASE_URL, pool_size=1, max_overflow=0, pool_timeout=3
    )
    for module in (sessions, consent, rate_limit):
        monkeypatch.setattr(
            module, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False)
        )
    try:
        answers = await asyncio.gather(
            *(
                client.post(
                    f"/v1/sessions/{call['session_id']}/support/reconnect",
                    headers={"Authorization": f"Bearer {token}"},
                )
                for _ in range(12)
            )
        )
    finally:
        await engine.dispose()
    assert sorted(a.status_code for a in answers) == [200] * 10 + [429] * 2


async def test_a_service_key_with_odd_characters_is_only_wrong(client):
    call = await _call(client)
    url = f"/v1/sessions/{call['session_id']}"
    headers = {"X-Service-Key": "schl\u00fcssel".encode("latin-1")}
    for method, path in (
        ("POST", f"{url}/end"), ("GET", url), ("GET", f"{url}/transcript"),
        ("POST", f"{url}/agent/mode"),
    ):
        body = {"mode": "SOLO"} if path.endswith("mode") else None
        resp = await client.request(method, path, headers=headers, json=body)
        assert resp.status_code == 401, path


async def test_recording_of_a_silent_supporter_starts_with_the_first_track(
    client, app, monkeypatch
):
    from app.routers import webhooks

    started: list[str] = []

    async def start(_lkapi, _session, _role, identity):
        started.append(identity)
        return True

    monkeypatch.setattr(webhooks, "_ensure_participant_egress", start)
    call = await _call(client)
    identity = (await _join(client, call["join_code"])).json()["livekit"]["identity"]
    await _webhook(app, "participant_joined", call, call["caller_livekit"]["identity"])
    await _webhook(app, "participant_joined", call, identity)
    await recordings_started()
    assert started == [call["caller_livekit"]["identity"]]


async def test_an_ended_call_gives_the_caller_no_token(client):
    for consent_first in (True, False):
        call = await _call(client, consent=consent_first)
        url = f"/v1/sessions/{call['session_id']}"
        auth = {"Authorization": f"Bearer {call['caller_session_token']}"}
        await client.post(f"{url}/end", headers=auth)
        for resp in (
            await client.post(f"{url}/consent", json=YES, headers=auth),
            await client.post(f"{url}/token/refresh", headers=auth),
        ):
            assert (resp.status_code, _code(resp)) == (410, "call_ended")
        (session,) = await _rows(Session, Session.id == uuid.UUID(call["session_id"]))
        assert session.state == SessionState.COMPLETED


async def test_no_join_without_sign_in_before_the_caller_agreed(client):
    call = await _call(client, consent=False)
    assert _code(await _join(client, call["join_code"])) == "caller_not_ready"
    (session,) = await _rows(Session, Session.id == uuid.UUID(call["session_id"]))
    assert session.state == SessionState.PENDING and session.support_identity is None


async def test_agent_ends_the_call_for_the_caller(client):
    call = await _call(client)
    url = f"/v1/sessions/{call['session_id']}/end"
    assert (await client.post(url)).status_code == 401
    assert (await client.post(url, headers={"X-Service-Key": "wrong"})).status_code == 401
    resp = await client.post(url, headers={"X-Service-Key": "ci-service-key"})
    assert resp.status_code == 202
    assert _code(await _join(client, call["join_code"])) == "code_not_found"


# --- links ---------------------------------------------------------------


async def test_join_link_opens_the_page_and_the_log_hides_the_code(client):
    resp = await client.get("/j/k7r2xm")
    assert (resp.status_code, resp.headers["location"]) == (302, "/?join=K7R2XM")
    resp = await client.get("/j/%0d%0aSet-Cookie:x=1")
    assert "\n" not in resp.headers["location"] and ":" not in resp.headers["location"]

    from app.main import _DropQuery

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "%s %s", ("GET", "/livekit/j/K7R2XM?x=1"), None
    )
    _DropQuery().filter(record)
    assert "K7R2XM" not in json.dumps(record.args)
