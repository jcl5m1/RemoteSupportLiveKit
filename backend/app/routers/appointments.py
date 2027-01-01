"""Appointment requests (#2909): the agent writes, support users read.

The page is static/support-web/questions/index.html, filter "Appointments".
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select

from .. import schemas
from ..db import AsyncSessionLocal
from ..deps import SupportTokenPayload, require_service_key, require_support_user
from ..models import AppointmentRequest, Session, SessionState
from ..services import appointments, media_access

router = APIRouter(prefix="/v1/sessions", tags=["appointments"])
admin_router = APIRouter(prefix="/v1/admin/appointments", tags=["appointments"])


_STATES: dict[str, Literal["pending", "sent", "failed"]] = {
    "pending": "pending", "sending": "pending", "sent": "sent", "failed": "failed",
}


def _error(code: str, message: str, status_code: int) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


def _utc(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


@router.post("/{session_id}/appointment", response_model=schemas.AppointmentSaved)
async def save_appointment(
    session_id: uuid.UUID,
    body: schemas.AppointmentIn,
    _: None = Depends(require_service_key),
) -> schemas.AppointmentSaved:
    """The caller wants a person at another time. Auth: service (agent worker).
    Idempotent: a repeated ``client_event_id`` changes nothing. At most 3 requests for
    each session. A background task sends the email to the support team."""
    async with AsyncSessionLocal() as db:
        # The lock makes the limit exact, and it waits for a purge that runs now.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None or session.state == SessionState.PURGED:
            raise _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        known = (
            await db.execute(
                select(AppointmentRequest.client_event_id).where(
                    AppointmentRequest.session_id == session_id
                )
            )
        ).scalars().all()
        duplicate = body.client_event_id in known
        if not duplicate:
            if len(known) >= appointments.MAX_PER_SESSION:
                raise _error(
                    "rate_limit",
                    "Too many appointment requests in this call",
                    status.HTTP_429_TOO_MANY_REQUESTS,
                )
            db.add(AppointmentRequest(session_id=session_id, **body.model_dump()))
            await db.commit()
    return schemas.AppointmentSaved(client_event_id=body.client_event_id, duplicate=duplicate)


@admin_router.get("", response_model=schemas.AppointmentPage)
async def list_appointments(
    support: Annotated[SupportTokenPayload, Depends(require_support_user)],
    q: Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")] = "",
    since: datetime | None = None,
    until: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[int | None, Query(ge=1, lt=2**63)] = None,
) -> schemas.AppointmentPage:
    """Newest first. ``before_id`` is ``next_before_id`` of the previous page."""
    row = AppointmentRequest
    query = (
        select(row, Session.caller_name)
        .join(Session, Session.id == row.session_id)
        .where(Session.state != SessionState.PURGED)
        .order_by(row.id.desc())
        .limit(limit + 1)
    )
    if q := q.strip():
        columns = (row.preferred_time, row.contact, row.question, Session.caller_name)
        query = query.where(or_(*(c.icontains(q, autoescape=True) for c in columns)))
    if since is not None:
        query = query.where(row.occurred_at >= _utc(since))
    if until is not None:
        query = query.where(row.occurred_at < _utc(until))
    if before_id is not None:
        query = query.where(row.id < before_id)
    async with AsyncSessionLocal() as db:
        found = (await db.execute(query)).all()
    rows = found[:limit]
    await media_access.record_sessions(
        support.email, "appointments", Counter(r.session_id for r, _ in rows)
    )
    return schemas.AppointmentPage(
        appointments=[
            schemas.AppointmentOut(
                id=r.id,
                session_id=r.session_id,
                caller_name=name,
                occurred_at=r.occurred_at,
                preferred_time=r.preferred_time,
                contact=r.contact,
                question=r.question,
                email_state=_STATES[r.email_state],
                email_error=r.last_error,
                attempts=r.attempts,
                sent_at=r.sent_at,
            )
            for r, name in rows
        ],
        email_on=appointments.email_on(),
        next_before_id=rows[-1][0].id if len(found) > limit else None,
    )
