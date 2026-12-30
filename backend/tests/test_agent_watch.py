"""A live call without an agent gets one (#2689, #2685)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from livekit import api
from livekit.protocol.agent import Job, JobState, JobStatus
from livekit.protocol.agent_dispatch import AgentDispatchState
from sqlalchemy import select, text

from app.models import (
    ParticipantRole,
    Session,
    SessionFailure,
    SessionParticipant,
    SessionState,
)
from app.services import agent_watch
from app.services.livekit_tokens import room_name_for

NOW = datetime.now(UTC)


class _LiveKit:
    def __init__(self, people: list[str] | None) -> None:
        self.people = people  # None: the room does not exist
        self.sent: list[api.CreateAgentDispatchRequest] = []
        self.room = self.agent_dispatch = self
        self.dispatches: list[api.AgentDispatch] = []
        self.deleted: list[str] = []

    async def list_dispatch(self, room_name):
        return self.dispatches

    async def delete_dispatch(self, dispatch_id, room_name):
        self.deleted.append(dispatch_id)

    async def list_participants(self, request):
        if self.people is None:
            raise api.ServerError(code="not_found", msg="", status=404)
        return api.ListParticipantsResponse(
            participants=[api.ParticipantInfo(identity=i) for i in self.people]
        )

    async def create_dispatch(self, request):
        self.sent.append(request)
        return type("Dispatch", (), {"id": "AD_1"})()


@pytest.fixture(autouse=True)
async def _clean(app):
    agent_watch._tries.clear()
    async with agent_watch.AsyncSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions CASCADE"))
        await db.commit()


async def _call(
    *, agent_left: float | None = 60, caller_left=None, agent=True, caller_joined=300, **fields
):
    now = datetime.now(UTC)  # not at the import: the suite takes a minute
    sid = uuid.uuid4()
    fields.setdefault("state", SessionState.ACTIVE)
    fields.setdefault("room_name", room_name_for(sid))
    async with agent_watch.AsyncSessionLocal() as db:
        db.add(Session(id=sid, caller_identity="caller-1", **fields))
        await db.flush()
        for role, identity, left in (
            (ParticipantRole.CALLER, "caller-1", caller_left),
            (ParticipantRole.AGENT, "agent-AJ_1", agent_left),
        ):
            if role is ParticipantRole.AGENT and not agent:
                continue
            joined = caller_joined if role is ParticipantRole.CALLER else 300
            db.add(
                SessionParticipant(
                    session_id=sid,
                    role=role,
                    identity=identity,
                    joined_at=now - timedelta(seconds=joined),
                    left_at=None if left is None else now - timedelta(seconds=left),
                )
            )
        await db.commit()
    return sid


async def test_a_lost_agent_is_sent_again_with_the_same_data(app) -> None:
    sid = await _call()
    lk = _LiveKit(["caller-1"])
    assert await agent_watch.watch_once(lk) == 1
    assert await agent_watch.watch_once(lk) == 0  # the new one gets time to join
    (request,) = lk.sent
    assert request.room == room_name_for(sid)
    assert json.loads(request.metadata)["session_id"] == str(sid)
    assert json.loads(request.metadata)["caller_identity"] == "caller-1"


@pytest.mark.parametrize(
    ("call", "people"),
    [
        ({"agent_left": None}, ["caller-1"]),  # the agent is there
        ({"agent_left": 3}, ["caller-1"]),  # LiveKit can still send one
        # Test calls have none on purpose.
        ({"agent": False, "recording_enabled": False}, ["caller-1"]),
        ({"agent": False, "caller_joined": 1}, ["caller-1"]),  # it is still coming
        ({"caller_left": 5}, []),
        ({"state": SessionState.COMPLETED}, ["caller-1"]),
        ({}, ["caller-1", "agent-AJ_2"]),  # LiveKit was faster than the webhook
        ({}, ["support-1"]),
        ({}, None),
    ],
)
async def test_no_second_agent_and_no_agent_without_a_caller(app, call, people) -> None:
    await _call(**call)
    lk = _LiveKit(people)
    assert await agent_watch.watch_once(lk) == 0
    assert lk.sent == []


async def test_a_call_that_never_got_an_agent_gets_one(app) -> None:
    await _call(agent=False)
    lk = _LiveKit(["caller-1"])
    lk.dispatches = [api.AgentDispatch(id="AD_0", agent_name="support-agent")]  # no job
    assert await agent_watch.watch_once(lk) == 1
    assert lk.deleted == ["AD_0"]  # it must not bring a second agent later


@pytest.mark.parametrize(
    ("status", "age", "sent"),
    [
        (JobStatus.JS_PENDING, 2, 0),
        (JobStatus.JS_RUNNING, 2, 0),
        (JobStatus.JS_RUNNING, 60, 1),  # it had time to join
        (JobStatus.JS_FAILED, 2, 1),
    ],
)
async def test_an_agent_on_its_way_is_not_doubled(app, status, age, sent) -> None:
    await _call()
    lk = _LiveKit(["caller-1"])
    started = time.time_ns() - int(age * 1e9)
    job = Job(state=JobState(status=status, started_at=started))
    lk.dispatches = [
        api.AgentDispatch(
            id="AD_0", agent_name="support-agent", state=AgentDispatchState(jobs=[job])
        )
    ]
    assert await agent_watch.watch_once(lk) == sent
    assert len(lk.sent) == len(lk.deleted) == sent


async def test_an_agent_that_always_crashes_stays_out(app, monkeypatch) -> None:
    sid = await _call()
    monkeypatch.setattr(agent_watch, "RETRY_SECONDS", 0.0)
    lk = _LiveKit(["caller-1"])
    for _ in range(20):
        await agent_watch.watch_once(lk)
    assert len(lk.sent) == agent_watch.MAX_TRIES
    async with agent_watch.AsyncSessionLocal() as db:
        rows = (
            await db.execute(select(SessionFailure).where(SessionFailure.session_id == sid))
        ).scalars()
        assert [(r.failure_type, r.detail["code"]) for r in rows] == [("agent_missing", "not_back")]


async def test_a_late_end_of_the_old_agent_does_not_remove_the_new_one(app) -> None:
    from app.routers.webhooks import _handle_participant_joined, _handle_participant_left

    sid = await _call(agent_left=None)
    request = type("Req", (), {"app": app})()

    def event(name: str, identity: str) -> api.WebhookEvent:
        return api.WebhookEvent(
            event=name,
            room=api.Room(name=room_name_for(sid)),
            participant=api.ParticipantInfo(
                identity=identity, sid="PA_1", joined_at=int(NOW.timestamp())
            ),
        )

    await _handle_participant_joined(request, event("participant_joined", "agent-AJ_2"))
    await _handle_participant_left(request, event("participant_left", "agent-AJ_1"))
    async with agent_watch.AsyncSessionLocal() as db:
        row = await db.scalar(
            select(SessionParticipant).where(
                SessionParticipant.session_id == sid,
                SessionParticipant.role == ParticipantRole.AGENT,
            )
        )
        assert row.identity == "agent-AJ_2" and row.left_at is None


# --- without a working agent, an unverified supporter is silent (#2716) ---

GUEST, ROOM = "support-guest-1", "rs_another-id"


class _Room(_LiveKit):
    """A room with rights. ``people``: identity -> the person can speak."""

    def __init__(self, people: dict[str, bool]) -> None:
        super().__init__(list(people))
        self.rights = dict(people)
        self.changes: list[tuple[str, bool]] = []
        self.joined: dict[str, int] = {}
        self.down = False

    async def list_participants(self, request):
        async with agent_watch.AsyncSessionLocal() as db:
            rooms = (await db.execute(select(Session.room_name))).scalars().all()
        if request.room not in rooms:
            return api.ListParticipantsResponse()
        if self.down:
            raise RuntimeError("LiveKit is down")
        return api.ListParticipantsResponse(
            participants=[
                api.ParticipantInfo(
                    identity=i,
                    joined_at=self.joined.get(i, 0),
                    permission=api.ParticipantPermission(can_publish=can),
                )
                for i, can in self.rights.items()
            ]
        )

    async def update_participant(self, request):
        right = request.permission
        assert right.can_subscribe and right.can_publish == right.can_publish_data
        self.changes.append((request.identity, right.can_publish))
        self.rights[request.identity] = right.can_publish


@pytest.fixture
def clock(monkeypatch):
    clock = type("Clock", (), {"now": 1000.0})()
    monkeypatch.setattr(agent_watch, "_clock", lambda: clock.now)
    agent_watch._beats.clear()
    agent_watch._silenced.clear()
    yield clock
    agent_watch._beats.clear()
    agent_watch._silenced.clear()


async def _with_supporter(identity: str = GUEST) -> uuid.UUID:
    # As in a real call: the room name does not have the id of the session.
    return await _call(agent_left=None, support_identity=identity, room_name=ROOM)


async def test_a_supporter_is_silent_soon_after_the_last_beat(app, clock) -> None:
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    for _ in range(20):
        assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (True, False)
        await agent_watch.guard_once(lk)
        clock.now += 1
    assert lk.changes == []
    # LiveKit still lists the agent.
    clock.now += agent_watch.BEAT_LOST_SECONDS
    await agent_watch.guard_once(lk)
    assert lk.changes == [(GUEST, False)]  # and nobody else
    await agent_watch.guard_once(lk)
    assert len(lk.changes) == 1
    # A new connection with an older right.
    lk.rights[GUEST] = True
    await agent_watch.guard_once(lk)
    assert lk.changes == [(GUEST, False)] * 2


async def test_a_short_loss_of_the_beat_changes_nothing(app, clock) -> None:
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    await agent_watch.beat(lk, sid, "agent-AJ_1")
    clock.now += agent_watch.BEAT_LOST_SECONDS - 1
    await agent_watch.guard_once(lk)
    assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (True, False)
    await agent_watch.guard_once(lk)
    assert lk.changes == []


async def test_a_restart_of_the_backend_silences_nobody(app, clock) -> None:
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    await agent_watch.guard_once(lk)  # it knows no beat yet
    clock.now += 2
    await agent_watch.beat(lk, sid, "agent-AJ_1")
    await agent_watch.guard_once(lk)
    assert lk.changes == []


async def test_the_agent_hears_once_that_the_supporter_was_silenced(app, clock) -> None:
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    await agent_watch.beat(lk, sid, "agent-AJ_1")
    clock.now += agent_watch.BEAT_LOST_SECONDS + 1
    await agent_watch.guard_once(lk)
    assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (True, True)
    assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (True, False)


async def test_a_beat_during_the_change_is_told_after_it(app, clock) -> None:
    """The right that the agent gives back must not come before the silence."""
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    await agent_watch.beat(lk, sid, "agent-AJ_1")
    clock.now += agent_watch.BEAT_LOST_SECONDS + 1
    update, answers = lk.update_participant, []

    async def slow(request):
        answers.append(await agent_watch.beat(lk, sid, "agent-AJ_1"))
        await update(request)

    lk.update_participant = slow
    await agent_watch.guard_once(lk)
    answers.append(await agent_watch.beat(lk, sid, "agent-AJ_1"))
    assert answers == [(True, False), (True, True)]


@pytest.mark.parametrize("identity", ["support-abc", None])
async def test_a_signed_in_supporter_keeps_the_sound(app, clock, identity) -> None:
    await _with_supporter(identity)
    lk = _Room({"caller-1": True, "support-abc": True})
    for _ in range(3):
        await agent_watch.guard_once(lk)
        clock.now += agent_watch.BEAT_LOST_SECONDS + 1
    assert lk.changes == []


async def test_only_the_newest_agent_counts(app, clock) -> None:
    sid = await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: False, "agent-AJ_1": True, "agent-AJ_2": True})
    lk.joined = {"agent-AJ_1": 100, "agent-AJ_2": 200}
    assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (False, False)
    assert await agent_watch.beat(lk, sid, "agent-AJ_2") == (True, False)
    assert await agent_watch.beat(lk, sid, "agent-AJ_1") == (False, False)
    assert await agent_watch.beat(lk, sid, "agent-AJ_9") == (False, False)
    # The next agent, while the old one is still in the list.
    lk.rights["agent-AJ_3"], lk.joined["agent-AJ_3"] = True, 300
    assert await agent_watch.beat(lk, sid, "agent-AJ_3") == (True, False)


async def test_one_broken_call_does_not_stop_the_others(app, clock) -> None:
    await _with_supporter()
    lk = _Room({"caller-1": True, GUEST: True})
    await agent_watch.guard_once(lk)
    clock.now += agent_watch.BEAT_LOST_SECONDS + 1
    lk.down = True
    await agent_watch.guard_once(lk)
    lk.down = False
    await agent_watch.guard_once(lk)
    assert lk.changes == [(GUEST, False)]


@pytest.mark.parametrize(
    ("others", "changes"),
    [({}, [(GUEST, False)]), ({"agent-AJ_2": True}, [])],
)
async def test_the_supporter_is_silent_when_the_agent_leaves(app, clock, others, changes) -> None:
    from app.routers.webhooks import _handle_participant_left

    sid = await _with_supporter()
    # The list of LiveKit can still have the person who left.
    lk = _Room({"caller-1": True, GUEST: True, "support-abc": True, "agent-AJ_1": True, **others})
    lk.joined = {"agent-AJ_2": 200}
    if others:
        await agent_watch.beat(lk, sid, "agent-AJ_2")
    app.state.lkapi = lk
    event = api.WebhookEvent(
        event="participant_left",
        room=api.Room(name=ROOM),
        participant=api.ParticipantInfo(identity="agent-AJ_1", sid="PA_1"),
    )
    await _handle_participant_left(type("Req", (), {"app": app})(), event)
    assert lk.changes == changes


async def test_the_beat_needs_the_service_key(client, app, clock) -> None:
    sid = await _with_supporter()
    app.state.lkapi = _Room({"caller-1": True, GUEST: True, "agent-AJ_1": True})
    url, body = f"/v1/sessions/{sid}/agent/heartbeat", {"identity": "agent-AJ_1"}
    assert (await client.post(url, json=body)).status_code == 401
    resp = await client.post(url, json=body, headers={"X-Service-Key": "ci-service-key"})
    assert (resp.status_code, resp.json()) == (200, {"active": True, "silenced": False})
