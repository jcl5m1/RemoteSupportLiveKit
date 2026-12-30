"""Callers who wait for a person, and the supporters on duty (#2666).

The page is static/support-web/waiting/index.html.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials

from .. import schemas
from ..db import AsyncSessionLocal
from ..deps import (
    SupportTokenPayload,
    is_service_key,
    require_caller_session,
    require_support_user,
    security,
)
from ..models import Session
from ..services import dispatch, room_people, support_requests, web_push
from ..services.rate_limit import check_rate_limit

router = APIRouter(prefix="/v1/sessions", tags=["support"])
support_router = APIRouter(prefix="/v1/support", tags=["support"])
logger = logging.getLogger("remote-support-backend")


def _error(code: str, message: str, status_code: int) -> NoReturn:
    raise HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


@router.post("/{session_id}/support-request", response_model=schemas.SupportRequestResult)
async def request_support(
    session_id: uuid.UUID,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """The caller asks for a person. Auth: the caller (the button), or the service
    key (the agent, when the caller asks by voice)."""
    by_voice = is_service_key(request.headers.get("X-Service-Key"))
    if not by_voice and require_caller_session(credentials).session_id != session_id:
        _error("forbidden", "Token does not authorize this session", status.HTTP_403_FORBIDDEN)
    if not await check_rate_limit(
        key=f"support-request:session:{session_id}", limit=10, window_seconds=60
    ):
        _error("rate_limit", "Too many requests. Wait a minute and try again.",
               status.HTTP_429_TOO_MANY_REQUESTS)

    lkapi = request.app.state.lkapi
    if not by_voice:
        # An alert without a caller in the call would waste a supporter's time.
        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
        if session is None or session.caller_identity not in await room_people.identities(
            lkapi, session.room_name
        ):
            _error("caller_not_ready", "You are not in the call yet. Try again in a moment.",
                   status.HTTP_409_CONFLICT)
    try:
        result = await support_requests.ask(session_id)
    except support_requests.CallNotActive:
        _error("call_ended", "The call has ended", status.HTTP_410_GONE)

    # The app shows the result; the agent says it when the button was used.
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id, with_for_update=True)
        assert session is not None
        session.metadata_version += 1
        await db.commit()
    try:
        await dispatch.update_room_metadata(
            lkapi,
            session,
            support_request={
                **result.model_dump(),
                "source": "voice" if by_voice else "button",
                "at": datetime.now(UTC).isoformat(),
            },
        )
    except Exception as exc:  # noqa: BLE001 -- the answer below has the result
        logger.warning("room metadata not updated after a support request: %s", exc)
    return result


@support_router.get("/waiting", response_model=schemas.WaitingList)
async def waiting_callers(
    rings: bool = False, support: SupportTokenPayload = Depends(require_support_user)
):
    """The waiting list. The open page asks every few seconds. ``rings``: its sound
    is on, so an alert reaches the person also without web push. Auth: support user."""
    async with AsyncSessionLocal() as db:
        on_duty = await support_requests.page_seen(db, support.user_id, rings)
        callers = await support_requests.waiting(db)
        await db.commit()
    return schemas.WaitingList(
        on_duty=on_duty, push_public_key=web_push.public_key(), waiting=callers
    )


@support_router.post("/duty", response_model=schemas.DutyOut)
async def set_duty(
    body: schemas.DutyIn, support: SupportTokenPayload = Depends(require_support_user)
):
    """Switch "on duty" on or off, and store the browser for alerts. Auth: support
    user, for this person only."""
    if body.push_endpoint is not None and not web_push.endpoint_allowed(body.push_endpoint):
        _error("push_not_supported", "This browser has an unknown push service",
               status.HTTP_400_BAD_REQUEST)
    on_duty = await support_requests.set_duty(
        support.user_id, support.email, body.on_duty, body.push_endpoint
    )
    return schemas.DutyOut(on_duty=on_duty)


@support_router.post("/push-test", response_model=schemas.PushTestResult)
async def push_test(support: SupportTokenPayload = Depends(require_support_user)):
    """Send one alert to the browsers of this supporter. Auth: support user."""
    if not await check_rate_limit(
        key=f"push-test:{support.user_id}", limit=5, window_seconds=60
    ):
        _error("rate_limit", "Too many tests. Wait a minute.", status.HTTP_429_TOO_MANY_REQUESTS)
    results = await support_requests.push_to([support.user_id])
    return schemas.PushTestResult(sent=sum(result == "sent" for _, result in results))
