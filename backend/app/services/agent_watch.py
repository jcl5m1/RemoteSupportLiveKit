"""Bring the agent back into a call that lost it (#2689).

LiveKit can send a new agent by itself when an agent worker dies. Its own server
does not, and no server can while the worker is still starting, for example in a
deploy. So the backend looks for live calls whose agent left some time ago and
sends one, until an agent is there.

The state is in the database (``session_participants``), so a restart of the
backend loses nothing but the number of tries.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

from livekit import api
from sqlalchemy import select
from sqlalchemy.orm import aliased

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import ParticipantRole, Session, SessionParticipant, SessionState
from ..schemas import FailureDetail
from . import dispatch, failures
from .livekit_tokens import is_agent_identity

logger = logging.getLogger(__name__)
settings = get_settings()

MAX_TRIES = 6  # for one session, so that an agent that always crashes stays out
RETRY_SECONDS = 20.0  # time for a new agent to join

_tries: dict[uuid.UUID, tuple[int, float]] = {}  # tries, time of the next one


async def _without_agent() -> list[Session]:
    """Live calls with a caller whose agent left. A call that never had an agent
    is not here: test calls have none on purpose."""
    agent, caller = aliased(SessionParticipant), aliased(SessionParticipant)
    limit = datetime.now(UTC) - timedelta(seconds=settings.agent_return_seconds)
    async with AsyncSessionLocal() as db:
        query = (
            select(Session)
            .join(agent, (agent.session_id == Session.id) & (agent.role == ParticipantRole.AGENT))
            .join(
                caller, (caller.session_id == Session.id) & (caller.role == ParticipantRole.CALLER)
            )
            .where(
                Session.state == SessionState.ACTIVE,
                agent.left_at < limit,
                caller.left_at.is_(None),
            )
        )
        return list((await db.execute(query)).scalars())


async def _needs_agent(lkapi: api.LiveKitAPI, session: Session) -> bool:
    """LiveKit says that the caller is there and no agent is. The rows can be
    wrong, and a dispatch would open a room again that is closed."""
    try:
        resp = await lkapi.room.list_participants(
            api.ListParticipantsRequest(room=session.room_name)
        )
    except api.ServerError as exc:
        if exc.code == api.ServerErrorCode.NOT_FOUND:
            return False
        raise
    people = [p.identity for p in resp.participants]
    return session.caller_identity in people and not any(map(is_agent_identity, people))


async def watch_once(lkapi: api.LiveKitAPI) -> int:
    """Returns the number of agents that were sent."""
    now = time.monotonic()
    sessions = await _without_agent()
    sent = 0
    for session in sessions:
        tries, not_before = _tries.get(session.id, (0, 0.0))
        if now < not_before or tries > MAX_TRIES:
            continue
        try:
            if not await _needs_agent(lkapi, session):
                _tries[session.id] = (tries, now + RETRY_SECONDS / 2)
                continue
            _tries[session.id] = (tries + 1, now + RETRY_SECONDS)
            if tries == MAX_TRIES:
                await failures.record(
                    session.id,
                    failures.AGENT_MISSING,
                    f"{failures.AGENT_MISSING}:not_back",
                    detail=FailureDetail(role=ParticipantRole.AGENT, code="not_back"),
                )
                continue
            await dispatch.dispatch_agent(lkapi, session)
            sent += 1
            logger.warning("agent sent again: session=%s try=%d", session.id, tries + 1)
        except Exception as exc:  # noqa: BLE001 -- the next round tries again
            logger.warning("agent not sent again to %s: %s", session.id, type(exc).__name__)
    if len(_tries) > 1000:  # ended calls
        _tries.clear()
    return sent


async def watch(lkapi: api.LiveKitAPI, interval: float = 3.0) -> None:
    """Background task of the backend. Never ends by itself."""
    while True:
        await asyncio.sleep(interval)
        try:
            await watch_once(lkapi)
        except Exception:  # noqa: BLE001
            logger.exception("agent watch failed")
