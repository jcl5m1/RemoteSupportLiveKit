"""A live call must have an agent (#2689, #2685).

LiveKit gives a dispatch to a worker only once. If no worker is free at that
moment (busy CPU, a deploy), the call never gets an agent. LiveKit can send a new
agent when a worker dies, but its own server does not. So the backend looks for
live calls without an agent and sends one, until an agent is there.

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
from livekit.protocol.agent import JobStatus
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import ParticipantRole, Session, SessionParticipant, SessionState
from ..schemas import FailureDetail
from . import dispatch, failures
from .livekit_tokens import is_agent_identity

logger = logging.getLogger(__name__)
settings = get_settings()

MAX_TRIES = 12  # for one session, so that an agent that always crashes stays out
RETRY_SECONDS = 5.0
JOIN_SECONDS = 20.0  # a job that LiveKit gave to a worker has this time to join

_tries: dict[uuid.UUID, tuple[int, float]] = {}  # tries, time of the next one


async def _without_agent() -> list[Session]:
    """Live calls with a caller whose agent left or never came. Test calls without
    metered features have no agent on purpose; they also have no recording."""
    agent, caller = aliased(SessionParticipant), aliased(SessionParticipant)
    now = datetime.now(UTC)
    left = now - timedelta(seconds=settings.agent_return_seconds)
    late = now - timedelta(seconds=settings.agent_first_seconds)
    async with AsyncSessionLocal() as db:
        query = (
            select(Session)
            .outerjoin(
                agent, (agent.session_id == Session.id) & (agent.role == ParticipantRole.AGENT)
            )
            .join(
                caller, (caller.session_id == Session.id) & (caller.role == ParticipantRole.CALLER)
            )
            .where(
                Session.state == SessionState.ACTIVE,
                caller.left_at.is_(None),
                or_(
                    agent.left_at < left,
                    and_(
                        agent.id.is_(None),
                        Session.recording_enabled.is_(True),
                        caller.joined_at < late,
                    ),
                ),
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


async def _send(lkapi: api.LiveKitAPI, session: Session) -> bool:
    """Replace the dispatch, so that a call never has two that can bring an agent.
    False if an agent is on its way."""
    old = [
        d
        for d in await lkapi.agent_dispatch.list_dispatch(room_name=session.room_name)
        if d.agent_name == settings.livekit_agent_name
    ]
    limit = time.time_ns() - int(JOIN_SECONDS * 1e9)
    for job in (job for d in old for job in d.state.jobs):
        if job.state.status in (JobStatus.JS_PENDING, JobStatus.JS_RUNNING) and (
            max(job.state.started_at, job.state.updated_at) > limit
        ):
            return False
    for d in old:
        await lkapi.agent_dispatch.delete_dispatch(d.id, session.room_name)
    await dispatch.dispatch_agent(lkapi, session)
    return True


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
                _tries[session.id] = (tries, now + RETRY_SECONDS)
                continue
            if tries == MAX_TRIES:
                _tries[session.id] = (tries + 1, now)
                await failures.record(
                    session.id,
                    failures.AGENT_MISSING,
                    f"{failures.AGENT_MISSING}:not_back",
                    detail=FailureDetail(role=ParticipantRole.AGENT, code="not_back"),
                )
                continue
            _tries[session.id] = (tries, now + RETRY_SECONDS)
            if not await _send(lkapi, session):
                continue
            _tries[session.id] = (tries + 1, now + RETRY_SECONDS)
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
