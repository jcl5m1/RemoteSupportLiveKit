"""A live call that lost its agent gets a new one (#2689)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from livekit import api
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


async def _call(*, agent_left: float | None = 60, caller_left=None, agent=True, **fields):
    sid = uuid.uuid4()
    fields.setdefault("state", SessionState.ACTIVE)
    async with agent_watch.AsyncSessionLocal() as db:
        db.add(Session(id=sid, room_name=room_name_for(sid), caller_identity="caller-1", **fields))
        await db.flush()
        for role, identity, left in (
            (ParticipantRole.CALLER, "caller-1", caller_left),
            (ParticipantRole.AGENT, "agent-AJ_1", agent_left),
        ):
            if role is ParticipantRole.AGENT and not agent:
                continue
            db.add(
                SessionParticipant(
                    session_id=sid,
                    role=role,
                    identity=identity,
                    joined_at=NOW - timedelta(seconds=300),
                    left_at=None if left is None else NOW - timedelta(seconds=left),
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
        ({"agent": False}, ["caller-1"]),  # test calls have none on purpose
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


async def test_an_agent_that_always_crashes_stays_out(app, monkeypatch) -> None:
    sid = await _call()
    monkeypatch.setattr(agent_watch, "RETRY_SECONDS", 0.0)
    lk = _LiveKit(["caller-1"])
    for _ in range(12):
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
