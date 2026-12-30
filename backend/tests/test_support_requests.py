"""A caller asks for a person; the supporters on duty get an alert (#2666)."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.db as db_module
import app.routers.support as support_router
from app.core.firebase_auth import AuthError, FirebaseTokenVerifier, SupportPrincipal
from app.models import PushSubscription, Session, SessionParticipant, SupportDuty, SupportRequest
from app.services import rate_limit, support_requests, web_push

from .test_join_guard import YES, _call, _code

SERVICE = {"X-Service-Key": "test-service-key"}
KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAE"  # the number 1: a test key
PUSH = "https://fcm.googleapis.com/fcm/send/"


class _PushServices:
    """Answers in place of the push services."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status: dict[str, int] = {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status.get(str(request.url), 201))


@pytest.fixture
async def push(monkeypatch, db):
    services = _PushServices()
    monkeypatch.setattr(web_push.settings, "web_push_private_key", KEY)
    monkeypatch.setattr(support_requests.settings, "service_api_key", "test-service-key")
    monkeypatch.setattr(
        web_push,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(services.answer)),
    )

    def verify(self, token: str) -> SupportPrincipal:
        if not token.startswith("s:"):
            raise AuthError("invalid_token")
        return SupportPrincipal(token, f"{token[2:]}@example.com", token[2:], False, None)

    monkeypatch.setattr(FirebaseTokenVerifier, "verify", verify)
    monkeypatch.setattr(
        FirebaseTokenVerifier, "email_allowed", lambda self, email: email.endswith("@example.com")
    )
    await db.execute(delete(SupportDuty))
    await db.execute(delete(SupportRequest))
    await db.commit()
    return services


def _as(name: str) -> dict[str, str]:
    return {"Authorization": f"Bearer s:{name}"}


async def _duty(client, name: str, on: bool = True, endpoint: str | None = None):
    """Switch the duty. The page stays open with its sound on."""
    resp = await client.post(
        "/v1/support/duty", json={"on_duty": on, "push_endpoint": endpoint}, headers=_as(name)
    )
    await client.get("/v1/support/waiting?rings=true", headers=_as(name))
    return resp


async def _close_page(db, name: str, ago: timedelta = timedelta(minutes=5)) -> None:
    await db.execute(
        update(SupportDuty)
        .where(SupportDuty.user_id == f"s:{name}")
        .values(page_seen_at=datetime.now(UTC) - ago, page_rings_at=datetime.now(UTC) - ago)
    )
    await db.commit()


async def _ask(client, call: dict, *, voice: bool = False):
    headers = SERVICE if voice else {"Authorization": f"Bearer {call['caller_session_token']}"}
    resp = await client.post(f"/v1/sessions/{call['session_id']}/support-request", headers=headers)
    return resp


async def _waiting(client, name: str = "eve") -> list[dict]:
    resp = await client.get("/v1/support/waiting", headers=_as(name))
    assert resp.status_code == 200
    return resp.json()["waiting"]


async def _age_alert(db, session_id: str, by: timedelta = timedelta(minutes=3)) -> None:
    await db.execute(
        update(SupportRequest)
        .where(SupportRequest.session_id == uuid.UUID(session_id))
        .values(alerted_at=SupportRequest.alerted_at - by)
    )
    await db.commit()


async def test_alert_reaches_a_closed_page(db, client, push):
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana")
    call = await _call(client, name="Private Name")

    result = (await _ask(client, call)).json()

    assert result == {"state": "alerted", "people": 1, "answer_seconds": 120}
    [sent] = push.requests
    assert str(sent.url) == PUSH + "dana"
    # Nothing about the caller or the call goes to the push service.
    assert sent.content == b""
    everything = f"{sent.url} {sent.headers}"
    assert "Private" not in everything and call["session_id"] not in everything
    assert sent.headers["urgency"] == "high" and sent.headers["ttl"] == "120"
    scheme, _, rest = sent.headers["authorization"].partition(" ")
    parts = dict(p.strip().split("=", 1) for p in rest.split(","))
    assert scheme == "vapid" and parts["k"] == web_push.public_key()
    claims = jwt.decode(
        parts["t"],
        ec.derive_private_key(1, ec.SECP256R1()).public_key(),
        algorithms=["ES256"],
        audience="https://fcm.googleapis.com",
    )
    assert claims["sub"].startswith("https://")
    assert [w["caller_name"] for w in await _waiting(client)] == ["Private Name"]


async def test_nobody_on_duty_is_the_default(client, push):
    await client.get("/v1/support/waiting", headers=_as("dana"))  # only looked
    call = await _call(client)
    assert (await _ask(client, call)).json()["state"] == "nobody_on_duty"
    assert push.requests == []
    # The caller is on the list, and can ask again at once.
    assert len(await _waiting(client)) == 1
    await _duty(client, "dana")
    assert (await _ask(client, call)).json()["state"] == "alerted"


async def test_off_duty_gets_no_alert(client, push):
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _duty(client, "dana", on=False)
    call = await _call(client)
    assert (await _ask(client, call)).json()["state"] == "nobody_on_duty"
    assert push.requests == []


async def test_a_person_counts_once(db, client, push):
    for n in range(3):
        await _duty(client, "dana", endpoint=f"{PUSH}dana{n}")
    await _duty(client, "erik")  # only the open page
    call = await _call(client)
    assert (await _ask(client, call)).json()["people"] == 2
    assert len(push.requests) == 3


async def test_only_true_alerts_count(db, client, push):
    """A dead browser is no alert, and it goes out of the database."""
    for name in ("gone", "fails"):
        await _duty(client, name, endpoint=PUSH + name)
        await _close_page(db, name)
    push.status = {PUSH + "gone": 410, PUSH + "fails": 500}
    call = await _call(client)
    assert (await _ask(client, call)).json() == {
        "state": "not_reached", "people": 0, "answer_seconds": 120,
    }
    left = (await db.execute(select(PushSubscription.endpoint))).scalars().all()
    assert left == [PUSH + "fails"]
    # The same true answer again, and not "I already sent an alert".
    assert (await _ask(client, call)).json()["state"] == "not_reached"


async def test_old_duty_and_lost_permission_do_not_count(db, client, push, monkeypatch):
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana", ago=timedelta(days=15))
    call = await _call(client)
    assert (await _ask(client, call)).json()["state"] == "nobody_on_duty"
    await _duty(client, "dana")
    monkeypatch.setattr(FirebaseTokenVerifier, "email_allowed", lambda self, email: False)
    assert (await _ask(client, call)).json()["state"] == "nobody_on_duty"


async def test_limit_for_a_call(db, client, push, monkeypatch):
    monkeypatch.setattr(support_requests.settings, "support_alerts_per_address", 9)
    await _duty(client, "dana", endpoint=PUSH + "dana")
    call = await _call(client)
    assert (await _ask(client, call)).json()["state"] == "alerted"
    again = (await _ask(client, call)).json()
    assert (again["state"], again["people"]) == ("waiting", 1)
    for state in ("alerted", "alerted", "limit"):
        await _age_alert(db, call["session_id"])
        assert (await _ask(client, call)).json()["state"] == state
    assert len(push.requests) == 3
    assert len(await _waiting(client)) == 1  # still on the list


async def test_same_moment_sends_one_alert(client, push):
    await _duty(client, "dana", endpoint=PUSH + "dana")
    call = await _call(client)
    results = await asyncio.gather(*(_ask(client, call, voice=True) for _ in range(6)))
    assert sorted(r.json()["state"] for r in results).count("alerted") == 1
    assert len(push.requests) == 1


async def test_limit_for_an_address(client, push, monkeypatch):
    """The address is that of the caller's consent, also for a request by voice."""
    monkeypatch.setattr(support_requests.settings, "support_alerts_per_address", 2)
    await _duty(client, "dana", endpoint=PUSH + "dana")
    ip = "203.0.113.7"
    states = []
    for _ in range(3):
        call = await _call(client, consent=False)
        resp = await client.post(
            f"/v1/sessions/{call['session_id']}/consent",
            json=YES,
            headers={
                "Authorization": f"Bearer {call['caller_session_token']}", "X-Forwarded-For": ip,
            },
        )
        assert resp.status_code == 200
        states.append((await _ask(client, call, voice=True)).json()["state"])
    assert states == ["alerted", "alerted", "limit"]
    # Another address is not affected.
    assert (await _ask(client, await _call(client))).json()["state"] == "alerted"


async def test_limit_for_all(client, push, monkeypatch):
    monkeypatch.setattr(support_requests.settings, "support_alerts_total", 1)
    await _duty(client, "dana")
    states = [(await _ask(client, await _call(client))).json()["state"] for _ in range(2)]
    assert states == ["alerted", "limit"]


async def test_who_can_ask(client, push, app):
    call, other = await _call(client), await _call(client)
    path = f"/v1/sessions/{call['session_id']}/support-request"
    assert (await client.post(path)).status_code == 401
    assert (await client.post(path, headers=_as("dana"))).status_code == 401
    wrong = {"Authorization": f"Bearer {other['caller_session_token']}"}
    assert (await client.post(path, headers=wrong)).status_code == 403
    # Without consent, there is no call.
    early = await _call(client, consent=False)
    assert _code(await _ask(client, early)) == "call_ended"
    # A script that has a token, but no caller in the room.
    app.state.lkapi.room.people = ("agent-AJ_1",)
    assert _code(await _ask(client, call)) == "caller_not_ready"


async def test_supporter_joins_and_the_wait_ends(client, push):
    await _duty(client, "dana")
    call = await _call(client)
    await _ask(client, call)
    joined = await client.post(
        "/v1/sessions/join",
        json={"session_id": call["session_id"], "consent": YES},
        headers=_as("dana"),
    )
    assert joined.status_code == 200 and joined.json()["verified"] is True
    assert await _waiting(client) == []
    assert (await _ask(client, call)).json()["state"] == "joined"
    second = await client.post(
        "/v1/sessions/join",
        json={"session_id": call["session_id"], "consent": YES},
        headers=_as("erik"),
    )
    assert _code(second) == "role_occupied"


async def test_the_alert_needs_the_normal_join_rules(client, push):
    call = await _call(client)
    await _ask(client, call)
    body = {"session_id": call["session_id"]}
    assert (await client.post("/v1/sessions/join", json=body)).status_code == 401
    no_consent = await client.post("/v1/sessions/join", json=body, headers=_as("dana"))
    assert _code(no_consent) == "consent_required"


async def test_list_has_only_callers_in_a_call(db, client, push):
    ended, left, here = [await _call(client) for _ in range(3)]
    for call in (ended, left, here):
        await _ask(client, call)
    await client.post(
        f"/v1/sessions/{ended['session_id']}/end",
        headers={"Authorization": f"Bearer {ended['caller_session_token']}"},
    )
    now = datetime.now(UTC)
    db.add(
        SessionParticipant(
            session_id=uuid.UUID(left["session_id"]), role="caller", identity="caller-x",
            joined_at=now, left_at=now,
        )
    )
    await db.commit()
    assert [w["session_id"] for w in await _waiting(client)] == [here["session_id"]]
    assert _code(await _ask(client, ended)) == "call_ended"


async def test_list_is_for_supporters_only(app, client, push):
    assert (await client.get("/v1/support/waiting")).status_code == 401
    call = await _call(client)
    caller = {"Authorization": f"Bearer {call['caller_session_token']}"}
    for method, path in (
        ("GET", "/v1/support/waiting"), ("POST", "/v1/support/duty"),
        ("POST", "/v1/support/push-test"),
    ):
        resp = await client.request(method, path, headers=caller, json={"on_duty": True})
        assert resp.status_code == 401


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/x",
        "https://127.0.0.1/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://evilpush.services.mozilla.com.example/x",
        "https://push.services.mozilla.com@evil.example/x",
        "https://user:pw@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://fcm.googleapis.com:bad/x",
        "https://metadata.google.internal/x",
        "file:///etc/passwd",
        "https://fcm.googleapis.com/\x01",
        "https://fcm.googleapis.com/\x7f",
        "https://fcm.googleapis.com/\u2100",
        "https://\u2100.push.apple.com/x",
        "",
    ],
)
async def test_only_known_push_services(db, client, push, endpoint):
    resp = await _duty(client, "dana", endpoint=endpoint)
    assert _code(resp) == "push_not_supported"
    assert (await db.execute(select(func.count(PushSubscription.id)))).scalar_one() == 0


def test_known_push_services():
    for good in (
        PUSH + "a", "https://updates.push.services.mozilla.com/wpush/v2/a",
        "https://web.push.apple.com/a", "https://wns2-db5p.notify.windows.com/w/?token=a",
    ):
        assert web_push.endpoint_allowed(good), good


async def test_browser_belongs_to_the_last_person(db, client, push):
    await _duty(client, "dana", endpoint=PUSH + "shared")
    await _duty(client, "erik", endpoint=PUSH + "shared")
    rows = (await db.execute(select(PushSubscription.user_id))).scalars().all()
    assert rows == ["s:erik"]
    for n in range(12):
        await _duty(client, "erik", endpoint=f"{PUSH}{n}")
    rows = (await db.execute(select(PushSubscription.endpoint))).scalars().all()
    assert len(rows) == 10 and PUSH + "shared" not in rows and PUSH + "11" in rows


async def test_push_test_goes_to_this_person_only(client, push):
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _duty(client, "erik", endpoint=PUSH + "erik")
    resp = await client.post("/v1/support/push-test", headers=_as("dana"))
    assert resp.json() == {"sent": 1}
    assert [str(r.url) for r in push.requests] == [PUSH + "dana"]


async def test_without_a_key_only_the_open_page_counts(db, client, push, monkeypatch):
    for bad in ("not a key", "AAAA", "A" * 43, "/" * 43):
        monkeypatch.setattr(web_push.settings, "web_push_private_key", bad)
        assert web_push.public_key() is None, bad
    monkeypatch.setattr(web_push.settings, "web_push_private_key", "")
    await _duty(client, "dana", endpoint=PUSH + "dana")
    call = await _call(client)
    assert (await _ask(client, call)).json()["people"] == 1  # the page is open
    await _close_page(db, "dana")
    await _age_alert(db, call["session_id"])
    assert (await _ask(client, call)).json()["state"] == "not_reached"
    assert push.requests == []


async def test_room_metadata_tells_the_result(app, client, push, monkeypatch):
    seen = []

    async def update_metadata(request):
        seen.append(json.loads(request.metadata))

    monkeypatch.setattr(app.state.lkapi.room, "update_room_metadata", update_metadata)
    call = await _call(client)
    await _ask(client, call)
    await _ask(client, call, voice=True)
    asked = [m["support_request"] for m in seen if "support_request" in m]
    assert [(a["state"], a["source"]) for a in asked] == [
        ("nobody_on_duty", "button"), ("nobody_on_duty", "voice"),
    ]
    assert asked[0]["at"] < asked[1]["at"]
    versions = [m["v"] for m in seen]
    assert versions == sorted(set(versions))


async def test_agent_can_read_the_alert_after_a_restart(db, client, push):
    await _duty(client, "dana")
    call = await _call(client)
    path = f"/v1/sessions/{call['session_id']}"
    assert (await client.get(path, headers=SERVICE)).json()["support_alerted_at"] is None
    await _ask(client, call)
    assert (await client.get(path, headers=SERVICE)).json()["support_alerted_at"]
    await db.execute(
        update(Session)
        .where(Session.id == uuid.UUID(call["session_id"]))
        .values(support_identity="support-x")
    )
    await db.commit()
    assert (await client.get(path, headers=SERVICE)).json()["support_alerted_at"] is None


async def test_the_log_has_no_push_address(client, push, caplog):
    from app.main import _configure_logging

    _configure_logging("INFO")
    caplog.set_level(logging.INFO)
    await _duty(client, "dana", endpoint=PUSH + "secret-address")
    push.status = {PUSH + "secret-address": 500}
    await _ask(client, await _call(client))
    assert "web push refused" in caplog.text
    assert "secret-address" not in caplog.text




async def test_one_bad_address_does_not_stop_the_others(db, client, push):
    """Review 4: an address that httpx refuses, stored before the check was strict."""
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _duty(client, "mal", endpoint=PUSH + "mal")
    for name in ("dana", "mal"):
        await _close_page(db, name)
    await db.execute(
        update(PushSubscription)
        .where(PushSubscription.user_id == "s:mal")
        .values(endpoint="https://fcm.googleapis.com/\x01")
    )
    await db.commit()
    resp = await _ask(client, await _call(client))
    assert (resp.status_code, resp.json()["state"], resp.json()["people"]) == (200, "alerted", 1)


async def test_an_error_nobody_expected_is_unknown(db, client, push, monkeypatch):
    async def broken(*args):
        raise RuntimeError

    monkeypatch.setattr(web_push, "_send", broken)
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana")
    assert (await _ask(client, await _call(client))).json()["state"] == "unknown"


async def test_while_the_push_is_on_its_way(db, client, push, monkeypatch):
    """Review 5: no "not reached" before the push service answered."""
    gate, send = asyncio.Event(), web_push.send

    async def slow(http, endpoint):
        await gate.wait()
        return await send(http, endpoint)

    monkeypatch.setattr(web_push, "send", slow)
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana")
    call = await _call(client)
    first = asyncio.create_task(_ask(client, call))
    await asyncio.sleep(0.5)
    assert (await _ask(client, call, voice=True)).json()["state"] == "sending"
    gate.set()
    assert (await first).json()["state"] == "alerted"


async def test_the_backend_stopped_while_it_sent(db, client, push, monkeypatch):
    async def stop(ids):
        raise asyncio.CancelledError

    await _duty(client, "dana", endpoint=PUSH + "dana")
    call = await _call(client)
    with monkeypatch.context() as m:
        m.setattr(support_requests, "push_to", stop)
        with pytest.raises(asyncio.CancelledError):
            await support_requests.ask(uuid.UUID(call["session_id"]))
    await _age_alert(db, call["session_id"], by=timedelta(seconds=11))
    assert (await _ask(client, call)).json()["state"] == "unknown"


async def test_a_slow_push_service(db, client, push, monkeypatch):
    """Review 6: one limit for the whole request, and then no claim."""

    async def drip(request):
        await asyncio.sleep(5)

    monkeypatch.setattr(web_push, "TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(
        web_push, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(drip))
    )
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana")
    call = await _call(client)
    started = asyncio.get_running_loop().time()
    assert (await _ask(client, call)).json()["state"] == "unknown"
    assert asyncio.get_running_loop().time() - started < 2


async def test_an_alert_that_reached_nobody_does_not_count(db, client, push):
    """Review 10."""
    await _duty(client, "dana", endpoint=PUSH + "dana")
    await _close_page(db, "dana")
    push.status = {PUSH + "dana": 500}
    call = await _call(client)
    for _ in range(4):
        assert (await _ask(client, call)).json()["state"] == "not_reached"
        await _age_alert(db, call["session_id"])
    push.status = {}
    assert (await _ask(client, call)).json()["state"] == "alerted"


async def test_a_silent_page_is_no_alert(db, client, push):
    """Review 9: after a reload, the browser permits no sound before a click."""
    await _duty(client, "dana")
    await _close_page(db, "dana")
    await client.get("/v1/support/waiting", headers=_as("dana"))
    call = await _call(client)
    assert (await _ask(client, call)).json()["state"] == "not_reached"
    await _age_alert(db, call["session_id"])
    await client.get("/v1/support/waiting?rings=true", headers=_as("dana"))
    assert (await _ask(client, call)).json()["state"] == "alerted"


async def test_one_address_uses_a_small_part_of_all():
    fields = type(support_requests.settings).model_fields
    part = fields["support_alerts_per_address"].default / fields["support_alerts_total"].default
    assert part <= 0.1


@pytest.mark.parametrize(("calls", "each"), [(2, 10), (20, 1)])
async def test_the_connection_pool_stays_free(client, push, monkeypatch, calls, each):
    """Review 1: with the pool of production, 5 + 10 connections."""
    await _duty(client, "dana", endpoint=PUSH + "dana")
    asked = [await _call(client) for _ in range(calls)]
    engine = create_async_engine(db_module.engine.url, pool_timeout=3)
    real = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    for module in (support_requests, rate_limit, support_router):
        monkeypatch.setattr(module, "AsyncSessionLocal", real)

    async def bystander() -> float:
        await asyncio.sleep(0.2)
        started = asyncio.get_running_loop().time()
        await rate_limit.check_rate_limit(key="other", limit=9, window_seconds=60)
        return asyncio.get_running_loop().time() - started

    *answers, waited = await asyncio.gather(
        *(_ask(client, c) for c in asked for _ in range(each)), bystander()
    )
    await engine.dispose()
    assert {a.status_code for a in answers} == {200}
    assert waited < 2


async def test_storing_a_browser_does_not_change_the_duty(client, push):
    async def store(name: str, endpoint: str):
        body = {"on_duty": None, "push_endpoint": endpoint}
        return (await client.post("/v1/support/duty", json=body, headers=_as(name))).json()

    assert await store("dana", PUSH + "1") == {"on_duty": False}
    await _duty(client, "dana")
    assert await store("dana", PUSH + "2") == {"on_duty": True}
    await _duty(client, "dana", on=False)
    assert await store("dana", PUSH + "3") == {"on_duty": False}
