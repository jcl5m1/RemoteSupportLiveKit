"""Close abandoned sessions, and only those (#2616).

``sessions.updated_at`` changes only on control events (join, mode, AI toggle),
not when people speak. A quiet row therefore only makes a session a *candidate*.
LiveKit then says who is in the room. A session with a caller or a supporter in
its room is live and stays open, whatever its row says. If LiveKit gives no
answer, the session stays open and the next sweep looks again.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from livekit import api
from sqlalchemy import func, select

from ..db import AsyncSessionLocal
from ..models import ParticipantRole, Session, SessionParticipant, SessionState
from . import failures
from .livekit_tokens import role_from_identity

logger = logging.getLogger(__name__)

_HUMANS = (ParticipantRole.CALLER, ParticipantRole.SUPPORT)


async def _room_identities(lkapi: api.LiveKitAPI, room_name: str) -> list[str]:
    """Identities in the room; empty if the room does not exist."""
    try:
        resp = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))
    except api.ServerError as exc:
        if exc.code == api.ServerErrorCode.NOT_FOUND:
            return []
        raise
    return [p.identity for p in resp.participants]


async def close_abandoned_sessions(lkapi: api.LiveKitAPI, idle: timedelta) -> int:
    """End active sessions with no control event for ``idle`` and nobody in the
    room. Returns the number of closed sessions."""
    cutoff = datetime.now(UTC) - idle
    async with AsyncSessionLocal() as db:
        # A person who left a moment ago can still come back.
        last_seen = (
            select(
                func.max(
                    func.greatest(SessionParticipant.joined_at, SessionParticipant.left_at)
                )
            )
            .where(
                SessionParticipant.session_id == Session.id,
                SessionParticipant.role.in_(_HUMANS),
            )
            .scalar_subquery()
        )
        result = await db.execute(
            select(Session.id, Session.room_name).where(
                Session.state == SessionState.ACTIVE,
                Session.updated_at < cutoff,
                func.coalesce(last_seen, Session.updated_at) < cutoff,
            )
        )
        candidates = result.all()

    closed = 0
    for session_id, room_name in candidates:
        try:
            identities = await _room_identities(lkapi, room_name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("sweeper: no room state for %s, session stays open: %s", room_name, exc)
            continue
        if any(role_from_identity(i) in _HUMANS for i in identities):
            continue

        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
            if session is None or session.state != SessionState.ACTIVE:
                continue
            session.state = SessionState.COMPLETED
            session.ended_at = datetime.now(UTC)
            await db.commit()
        closed += 1
        # Before the delete: its room_finished webhook runs the same check, and
        # the first unclean_end row wins.
        await failures.unclean_end(session_id, "abandoned_room" if identities else "room_gone")
        await failures.check_finished_session(session_id)
        try:
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))
        except Exception as exc:  # noqa: BLE001
            logger.warning("sweeper failed to delete room %s: %s", room_name, exc)
    return closed
