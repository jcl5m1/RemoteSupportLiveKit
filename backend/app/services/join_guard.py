"""Protects the join codes against guessing (#2624).

A supporter without sign-in needs only a join code, so the code must be hard to
guess. A code has 32^6 (about 1.07 billion) values and lives 30 minutes.

* Each wrong try is one ``join_failures`` row. An address without sign-in gets
  ``JOIN_MAX_WRONG_PER_ADDRESS`` wrong tries in any 60 minutes.
* All wrong tries together count over all addresses. At
  ``JOIN_MAX_WRONG_TOTAL`` in any 60 minutes, an alarm opens (``join_alarms``).
  While it is open, only signed-in supporters can use a code. It closes when at
  most half of the limit is left, so it does not switch on and off.

Signed-in supporters are never refused here. All counts are in Postgres: a
backend restart changes nothing.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import metrics
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import JoinAlarm, JoinFailure, Session, SessionState
from .room_codes import normalize_code

logger = logging.getLogger("remote-support-backend")
settings = get_settings()

WINDOW = timedelta(hours=1)
# Failures hold IP addresses: keep them only as long as they are useful.
KEEP = timedelta(days=1)
# One check at a time. Without the lock, many requests at the same moment
# would all see the count from before the others.
_LOCK_KEY = 2624


def _refuse(code: str, message: str, status_code: int) -> HTTPException:
    metrics.JOINS_ATTEMPTED.labels(result=code).inc()
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


def address_key(ip: str) -> str:
    """The address to count. One IPv6 customer has a whole /64 network."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return "unknown"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network((address, 64), strict=False))
    return str(address)


async def _count(db: AsyncSession, now: datetime, *where) -> int:
    result = await db.execute(
        select(func.count()).where(JoinFailure.occurred_at > now - WINDOW, *where)
    )
    return result.scalar_one()


async def _open_alarm(db: AsyncSession) -> JoinAlarm | None:
    result = await db.execute(select(JoinAlarm).where(JoinAlarm.cleared_at.is_(None)).limit(1))
    return result.scalar_one_or_none()


async def _sign_in_required(db: AsyncSession, now: datetime) -> bool:
    alarm = await _open_alarm(db)
    if alarm is None:
        return False
    if await _count(db, now) > settings.join_max_wrong_total // 2:
        return True
    alarm.cleared_at = now
    logger.warning("join_alarm_cleared: supporters can join without sign-in again")
    return False


async def sign_in_required() -> bool:
    """True while the alarm is open. Shown to clients; the check is in ``look_up``."""
    async with AsyncSessionLocal() as db:
        required = await _sign_in_required(db, datetime.now(UTC))
        await db.commit()
        return required


async def _record_failure(db: AsyncSession, now: datetime, address: str, signed_in: bool) -> None:
    db.add(JoinFailure(address=address, signed_in=signed_in, occurred_at=now))
    await db.execute(delete(JoinFailure).where(JoinFailure.occurred_at < now - KEEP))
    await db.flush()
    total = await _count(db, now)
    if total >= settings.join_max_wrong_total and await _open_alarm(db) is None:
        db.add(JoinAlarm(raised_at=now, wrong_tries=total))
        metrics.JOIN_ALARMS.inc()
        logger.error(
            "join_alarm: %d wrong join codes in one hour; supporters must sign in", total
        )


async def look_up(
    raw_code: str, ip: str, *, signed_in: bool, token_hash: str | None = None
) -> uuid.UUID:
    """The session of a code that can still be used, or an HTTP error.

    Every code that opens no call counts as a wrong try: unknown, expired and
    used codes. ``token_hash``: the device that used the code can send the join
    again. Finding the session does not use up the code; the join does,
    under a lock on the session row.
    """
    address = address_key(ip)
    async with AsyncSessionLocal() as db:
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
        now = datetime.now(UTC)
        if not signed_in:
            if await _sign_in_required(db, now):
                raise _refuse(
                    "sign_in_required",
                    "Sign in with Google to join this call. Joining without sign-in is "
                    "off for now, because there were too many wrong codes.",
                    status.HTTP_403_FORBIDDEN,
                )
            wrong = await _count(
                db, now, JoinFailure.address == address, JoinFailure.signed_in.is_(False)
            )
            if wrong >= settings.join_max_wrong_per_address:
                raise _refuse(
                    "too_many_wrong_codes",
                    "There were too many wrong codes from your network. Wait one hour, "
                    "or sign in with Google.",
                    status.HTTP_429_TOO_MANY_REQUESTS,
                )

        result = await db.execute(
            select(Session)
            .where(Session.join_code == normalize_code(raw_code))
            .where(Session.state.in_([SessionState.PENDING, SessionState.ACTIVE]))
        )
        session = result.scalar_one_or_none()
        error: HTTPException | None = None
        if session is None:
            error = _refuse("code_not_found", "Join code not found", status.HTTP_404_NOT_FOUND)
        elif session.support_token_hash and session.support_token_hash == token_hash:
            pass  # the join of this device again; the answer got lost
        elif session.join_code_used_at is not None or session.support_identity is not None:
            error = _refuse(
                "role_occupied",
                "This code was already used. Ask the caller for a new call and a new code.",
                status.HTTP_409_CONFLICT,
            )
        elif session.join_code_expires_at and session.join_code_expires_at < now:
            error = _refuse("code_expired", "Join code has expired", status.HTTP_410_GONE)

        if error is not None:
            await _record_failure(db, now, address, signed_in)
            await db.commit()
            raise error
        assert session is not None
        session_id = session.id
        await db.commit()  # the alarm can have closed
        return session_id
