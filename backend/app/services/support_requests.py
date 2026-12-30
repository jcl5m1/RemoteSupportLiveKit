"""A caller asks for a person: alert the supporters on duty (#2666).

The caller hears the result, so each state must be true. A supporter counts as
alerted if a push service took the alert for one of the person's browsers, or if
the person has the page of waiting callers open, which rings by itself.

An alert holds no data about the caller. Only a signed-in supporter sees the list.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..deps import get_support_verifier
from ..models import (
    ConsentEvent,
    ParticipantRole,
    PushSubscription,
    Session,
    SessionParticipant,
    SessionState,
    SupportDuty,
    SupportRequest,
)
from ..schemas import SupportRequestResult, WaitingCaller
from . import consent, web_push
from .join_guard import address_key
from .rate_limit import check_rate_limit

logger = logging.getLogger("remote-support-backend")
settings = get_settings()

# The open page asks every 5 s, but a browser slows a hidden page down to one
# request in a minute.
PAGE_OPEN = timedelta(seconds=75)
# A supporter who did not open the page for this long gets no alerts, for example
# after the person left the company.
DUTY_VALID = timedelta(days=14)
MAX_BROWSERS = 10  # for each supporter


class CallNotActive(Exception):
    """The call has not started, or it has ended."""


async def _on_duty(db: AsyncSession, now: datetime) -> dict[str, bool]:
    """Supporters on duty: user id, and if the page is open."""
    rows = await db.execute(
        select(SupportDuty).where(
            SupportDuty.on_duty.is_(True), SupportDuty.page_seen_at > now - DUTY_VALID
        )
    )
    allowed = get_support_verifier().email_allowed
    return {
        d.user_id: d.page_seen_at is not None and d.page_seen_at > now - PAGE_OPEN
        for d in rows.scalars()
        if allowed(d.email)
    }


async def _endpoints(user_ids: list[str]) -> list[tuple[str, str]]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(PushSubscription.user_id, PushSubscription.endpoint).where(
                PushSubscription.user_id.in_(user_ids)
            )
        )
        return [(user_id, endpoint) for user_id, endpoint in rows]


async def push_to(user_ids: list[str]) -> list[str]:
    """Send one alert to each browser of these supporters. Returns the user id for
    each browser whose push service took it."""
    targets = await _endpoints(user_ids)
    async with web_push.http_client() as client:
        results = await asyncio.gather(*(web_push.send(client, e) for _, e in targets))
    gone = [e for (_, e), ok in zip(targets, results, strict=True) if ok is None]
    if gone:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(PushSubscription).where(PushSubscription.endpoint.in_(gone)))
            await db.commit()
    return [user for (user, _), ok in zip(targets, results, strict=True) if ok]


async def _under_limits(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """The hourly limits. The address comes from the caller's consent: a request by
    voice comes from the agent."""
    ip = await db.execute(
        select(ConsentEvent.ip_address)
        .where(ConsentEvent.session_id == session_id, ConsentEvent.role == consent.CALLER)
        .order_by(ConsentEvent.id.desc())
        .limit(1)
    )
    address = address_key(str(ip.scalar_one_or_none()))
    # The address first: one address must not use up the limit of all.
    return await check_rate_limit(
        key=f"support-alert:address:{address}",
        limit=settings.support_alerts_per_address,
        window_seconds=3600,
    ) and await check_rate_limit(
        key="support-alert:all", limit=settings.support_alerts_total, window_seconds=3600
    )


def _result(state, people: int = 0) -> SupportRequestResult:
    return SupportRequestResult(
        state=state, people=people, answer_seconds=settings.support_answer_seconds
    )


async def ask(session_id: uuid.UUID) -> SupportRequestResult:
    """Put the caller on the waiting list and alert the supporters on duty."""
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        # The lock: two requests at the same moment send one alert.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None or session.state != SessionState.ACTIVE or session.ended_at is not None:
            raise CallNotActive
        if session.support_identity is not None:
            return _result("joined")  # a call has one place for a supporter
        request = await db.get(SupportRequest, session_id)
        if request is None:
            request = SupportRequest(
                session_id=session_id, requested_at=now, alerts=0, alerted_people=0
            )
            db.add(request)
            await db.flush()

        last = request.alerted_at
        if last is not None and now - last < timedelta(seconds=settings.support_answer_seconds):
            people = request.alerted_people
            return _result("waiting" if people else "not_reached", people)
        supporters = await _on_duty(db, now)
        if not supporters:
            await db.commit()  # the caller is on the list
            return _result("nobody_on_duty")
        if request.alerts >= settings.support_alerts_per_call or not await _under_limits(
            db, session_id
        ):
            await db.commit()
            logger.warning("support request over the limit: session=%s", session_id)
            return _result("limit")
        request.alerted_at = now
        request.alerts += 1
        # Until the push services answered, only the open pages are sure.
        request.alerted_people = sum(supporters.values())
        await db.commit()

    pushed = await push_to(list(supporters))
    people = len({u for u, page_open in supporters.items() if page_open} | set(pushed))
    async with AsyncSessionLocal() as db:
        row = await db.get(SupportRequest, session_id)
        if row is not None:
            row.alerted_people = people
            await db.commit()
    logger.info(
        "support request: session=%s on_duty=%d alerted=%d", session_id, len(supporters), people
    )
    return _result("alerted" if people else "not_reached", people)


async def waiting(db: AsyncSession) -> list[WaitingCaller]:
    """Callers who asked for a person, are in the call, and have no supporter."""
    left = (
        select(SessionParticipant.id)
        .where(
            SessionParticipant.session_id == Session.id,
            SessionParticipant.role == ParticipantRole.CALLER,
            SessionParticipant.left_at.is_not(None),
        )
        .exists()
    )
    rows = await db.execute(
        select(SupportRequest, Session.caller_name)
        .join(Session, Session.id == SupportRequest.session_id)
        .where(
            Session.state == SessionState.ACTIVE,
            Session.ended_at.is_(None),
            Session.support_identity.is_(None),
            ~left,
        )
        .order_by(SupportRequest.requested_at)
        .limit(100)
    )
    return [
        WaitingCaller(
            session_id=r.session_id,
            caller_name=name,
            requested_at=r.requested_at,
            alerted_at=r.alerted_at,
            alerts=r.alerts,
        )
        for r, name in rows
    ]


async def set_duty(user_id: str, email: str, on_duty: bool, endpoint: str | None) -> None:
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        duty = await db.get(SupportDuty, user_id, with_for_update=True)
        if duty is None:
            duty = SupportDuty(user_id=user_id, email=email, on_duty=on_duty, changed_at=now)
            db.add(duty)
        elif duty.on_duty != on_duty:
            duty.changed_at = now
        duty.email = email
        duty.on_duty = on_duty
        duty.page_seen_at = now
        await db.flush()
        if endpoint is not None:
            # The browser belongs to the person who used it last.
            await db.execute(delete(PushSubscription).where(PushSubscription.endpoint == endpoint))
            db.add(PushSubscription(user_id=user_id, endpoint=endpoint))
            await db.flush()
            newest = (
                select(PushSubscription.id)
                .where(PushSubscription.user_id == user_id)
                .order_by(PushSubscription.id.desc())
                .limit(MAX_BROWSERS)
            )
            await db.execute(
                delete(PushSubscription).where(
                    PushSubscription.user_id == user_id, PushSubscription.id.not_in(newest)
                )
            )
        await db.commit()


async def page_seen(db: AsyncSession, user_id: str) -> bool:
    """The page of this supporter is open. Returns if the person is on duty."""
    duty = await db.get(SupportDuty, user_id)
    if duty is None or not duty.on_duty:
        return False
    duty.page_seen_at = datetime.now(UTC)
    return True
