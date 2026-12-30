"""The stored mode follows the people in the call (#2718)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from livekit import api
from sqlalchemy import text

from app.models import AgentMode, Session
from app.routers import webhooks

from .test_agent_watch import _call

ROOM, CALLER, SUPPORT = "rs_mode-room", "caller-1", "support-abc"
SOLO, ASSISTED, WRAP_UP = AgentMode.SOLO, AgentMode.ASSISTED, AgentMode.WRAP_UP


class _Rows:
    def __init__(self, app, sid) -> None:
        self.app, self.sid = app, sid

    async def event(self, name: str, identity: str, joined: int) -> AgentMode:
        """A webhook; ``joined``: when this connection of the person started."""
        await webhooks._dispatch(
            SimpleNamespace(app=self.app),
            api.WebhookEvent(
                event=f"participant_{name}",
                room=api.Room(name=ROOM),
                participant=api.ParticipantInfo(
                    identity=identity, sid=f"PA_{joined}", joined_at=joined
                ),
                created_at=joined + 5,
            ),
        )
        async with webhooks.AsyncSessionLocal() as db:
            session = await db.get(Session, self.sid)
            assert session is not None
            return session.agent_mode


@pytest.fixture
async def call(app):
    async with webhooks.AsyncSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions CASCADE"))
        await db.commit()
    sid = await _call(
        agent=False, room_name=ROOM, support_identity=SUPPORT, recording_enabled=False
    )
    return _Rows(app, sid)


NOW = 2_000_000_000


async def test_the_supporter_leaves_and_comes_back(call) -> None:
    assert await call.event("joined", SUPPORT, NOW) is ASSISTED
    assert await call.event("left", SUPPORT, NOW) is SOLO  # the caller is still there
    assert await call.event("joined", SUPPORT, NOW + 20) is ASSISTED


@pytest.mark.parametrize("support", [True, False])
async def test_the_caller_leaves_and_comes_back(call, support) -> None:
    if support:
        await call.event("joined", SUPPORT, NOW)
    assert await call.event("left", CALLER, NOW) is WRAP_UP
    assert await call.event("joined", CALLER, NOW + 20) is (ASSISTED if support else SOLO)


async def test_both_leave(call) -> None:
    await call.event("joined", SUPPORT, NOW)
    assert await call.event("left", CALLER, NOW) is WRAP_UP
    assert await call.event("left", SUPPORT, NOW) is WRAP_UP
    assert await call.event("joined", CALLER, NOW + 20) is SOLO


async def test_a_late_end_of_an_old_connection_changes_nothing(call) -> None:
    await call.event("joined", SUPPORT, NOW)
    for person in (CALLER, SUPPORT):
        await call.event("joined", person, NOW + 20)
        assert await call.event("left", person, NOW) is ASSISTED
