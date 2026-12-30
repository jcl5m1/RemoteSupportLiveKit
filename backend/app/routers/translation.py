"""Translation calls: audio-only rooms with the translation worker (docs/13).

Anyone with the call code can join, like an open call. Gated by
``settings.translation_calls_enabled``. Everyone must accept the translation
consent text before they get a token (services/consent.py). Nothing here starts
a recording, and the job metadata has no ``session_id``, so the worker stores no
transcript: the consent text says so.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request, status
from livekit import api

from .. import schemas
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..services import consent
from ..services.livekit_tokens import (
    build_guest_token,
    make_guest_identity,
    translation_room_name,
)
from ..services.names import require_name
from ..services.rate_limit import check_rate_limit, client_ip
from .calls import _error, _normalize_call_id

router = APIRouter(tags=["translation"])
settings = get_settings()


@router.post(
    "/v1/translation-calls/{call_id}/join", response_model=schemas.TranslationJoinResponse
)
async def join_translation_call(
    call_id: str, body: schemas.TranslationJoinRequest, request: Request
):
    """Mint a microphone-only LiveKit token for a translation call. Auth: none
    (code only), but ``403 consent_required`` / ``consent_declined`` without a
    "yes" to the translation text."""
    if not settings.translation_calls_enabled:
        _error("not_found", "Translation calls are disabled", status.HTTP_404_NOT_FOUND)
    normalized = _normalize_call_id(call_id)
    if not await check_rate_limit(
        key=f"translation-join:ip:{client_ip(request)}",
        limit=settings.open_call_join_rate_limit,
        window_seconds=60,
    ):
        _error("rate_limit", "Too many join attempts", status.HTTP_429_TOO_MANY_REQUESTS)

    room_name = translation_room_name(normalized)
    display_name = require_name(body.display_name)
    identity = make_guest_identity(display_name)
    async with AsyncSessionLocal() as db:
        await consent.check_answer(
            db,
            request,
            body.consent,
            question=consent.TRANSLATION,
            role=consent.GUEST,
            # The room name, so that an answer never counts for the open call
            # with the same code.
            call_id=room_name,
            identity=identity,
            display_name=display_name,
        )
        await db.commit()

    lkapi: api.LiveKitAPI = request.app.state.lkapi
    # Returns the existing room if it is live. LiveKit dispatches ``agents`` only
    # when it creates the room, so a second person gets no second worker.
    await lkapi.room.create_room(
        api.CreateRoomRequest(
            name=room_name,
            empty_timeout=settings.room_empty_timeout_seconds,
            departure_timeout=settings.room_departure_timeout_seconds,
            max_participants=settings.translation_call_max_participants,
            agents=[api.RoomAgentDispatch(agent_name=settings.translation_agent_name)],
        )
    )
    ttl = settings.livekit_token_ttl_seconds
    return schemas.TranslationJoinResponse(
        call_id=normalized,
        livekit=schemas.LiveKitCredentials(
            ws_url=settings.livekit_url,
            token=build_guest_token(
                room_name=room_name,
                identity=identity,
                display_name=display_name,
                ttl_seconds=ttl,
                microphone_only=True,
            ),
            room_name=room_name,
            identity=identity,
            expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
        ),
    )
