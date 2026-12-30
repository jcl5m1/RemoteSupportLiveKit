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
from . import dispatch, failures, room_people
from .livekit_tokens import UNVERIFIED_SUPPORT_PREFIX, is_agent_identity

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


# --- a supporter without sign-in speaks only while an agent works --------
#
# The agent gives the right to speak after its notice (agent/join_notice.py), and it
# listens for "hang up". LiveKit needs about 20 s to see that an agent is gone, so the
# agent calls ``beat`` every second while such a supporter is in the room. The next
# agent gives the right back after its own notice. After a short problem between the
# agent and the backend, the same agent gives it back (``silenced`` in the answer).

BEAT_LOST_SECONDS = 5.0

_clock = time.monotonic
# The agent of each call, and the time of its last beat ("" and the time of the first
# look, if no beat came since the start of the backend).
_beats: dict[uuid.UUID, tuple[str, float]] = {}
_silenced: dict[uuid.UUID, bool] = {}  # True: the change is done, tell the agent


async def _is_newest_agent(lkapi: api.LiveKitAPI, session_id: uuid.UUID, identity: str) -> bool:
    """An agent that hung can come back after the next one is in the call."""
    async with AsyncSessionLocal() as db:
        room = await db.scalar(select(Session.room_name).where(Session.id == session_id))
    if room is None:
        return False
    resp = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room))
    agents = [p for p in resp.participants if is_agent_identity(p.identity)]
    newest = max(agents, key=lambda p: (p.joined_at, p.joined_at_ms), default=None)
    return newest is not None and newest.identity == identity


async def beat(lkapi: api.LiveKitAPI, session_id: uuid.UUID, identity: str) -> tuple[bool, bool]:
    """(this is the agent of the call, its supporter was silenced since the last beat)"""
    known, _ = _beats.get(session_id, ("", 0.0))
    if known != identity and not await _is_newest_agent(lkapi, session_id, identity):
        return False, False
    _beats[session_id] = (identity, _clock())
    # Not while the change is on its way: the agent would be faster than it.
    if _silenced.get(session_id):
        del _silenced[session_id]
        return True, True
    return True, False


def _agent_lost(session_id: uuid.UUID) -> bool:
    _, at = _beats.setdefault(session_id, ("", _clock()))
    return _clock() - at > BEAT_LOST_SECONDS


async def silence_supporter(lkapi: api.LiveKitAPI, session: Session) -> None:
    """Take the right to speak from each supporter without sign-in who has it."""
    resp = await lkapi.room.list_participants(
        api.ListParticipantsRequest(room=session.room_name)
    )
    speakers = [
        p.identity
        for p in resp.participants
        if p.identity.startswith(UNVERIFIED_SUPPORT_PREFIX) and p.permission.can_publish
    ]
    if not speakers:
        return
    _silenced[session.id] = False
    try:
        for identity in speakers:
            await room_people.set_right_to_speak(lkapi, session.room_name, identity, False)
            logger.warning("no agent works: the supporter is silent: session=%s", session.id)
    finally:
        _silenced[session.id] = True


async def agent_left(lkapi: api.LiveKitAPI, session: Session, identity: str) -> None:
    """The webhook of LiveKit. It can come after the start of the next agent."""
    known, _ = _beats.get(session.id, ("", 0.0))
    if known not in ("", identity) and not _agent_lost(session.id):
        return
    try:
        await silence_supporter(lkapi, session)
    except Exception as exc:  # noqa: BLE001 -- ``guard_once`` tries again
        logger.warning("could not silence the supporter: %s", type(exc).__name__)


async def guard_once(lkapi: api.LiveKitAPI) -> None:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(Session).where(
                Session.state == SessionState.ACTIVE,
                Session.support_identity.startswith(UNVERIFIED_SUPPORT_PREFIX, autoescape=True),
            )
        )
        sessions = list(rows.scalars())
    live = {s.id for s in sessions}
    for known in (_beats, _silenced):
        for ended in [i for i in known if i not in live]:
            del known[ended]

    async def check(session: Session) -> None:
        if not _agent_lost(session.id):
            return
        try:
            await asyncio.wait_for(silence_supporter(lkapi, session), 5)
        except Exception as exc:  # noqa: BLE001 -- the next round tries again
            logger.warning("supporter not silenced in %s: %s", session.id, type(exc).__name__)

    await asyncio.gather(*map(check, sessions))


async def guard(lkapi: api.LiveKitAPI, interval: float = 1.0) -> None:
    """Background task of the backend. Never ends by itself."""
    while True:
        await asyncio.sleep(interval)
        try:
            await guard_once(lkapi)
        except Exception:  # noqa: BLE001
            logger.exception("agent guard failed")
