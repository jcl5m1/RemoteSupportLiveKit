"""Session lifecycle endpoints. Contract: docs/04-api-contract.md."""

from __future__ import annotations

import hmac
import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from livekit import api
from livekit.api.twirp_client import TwirpError
from sqlalchemy import delete, func, select

from .. import metrics, schemas
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..deps import (
    CallerTokenPayload,
    SupportTokenPayload,
    issue_caller_token,
    require_admin,
    require_caller_session,
    require_support_user,
)
from ..models import ConsentEvent, DataPurge, Recording, Session, SessionParticipant, SessionState
from ..services import consent, dispatch, storage
from ..services.livekit_tokens import (
    ParticipantRole,
    build_token,
    make_caller_identity,
    make_support_identity,
    room_name_for,
)
from ..services.rate_limit import check_rate_limit, client_ip
from ..services.room_codes import claim_code, normalize_code

router = APIRouter(prefix="/v1/sessions", tags=["sessions"])
settings = get_settings()
logger = logging.getLogger("remote-support-backend")

def _error(code: str, message: str, status_code: int = status.HTTP_400_BAD_REQUEST):
    raise HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


@router.get("/public-config", response_model=schemas.PublicConfig)
async def public_config():
    """Firebase web config for browser Google sign-in.

    The API key identifies the Firebase project to the Web SDK and is not a
    secret; it is already visible in any client that signs users in.
    """
    return schemas.PublicConfig(
        firebase_api_key=settings.firebase_web_api_key or None,
        firebase_auth_domain=settings.firebase_auth_domain,
        firebase_project_id=settings.firebase_project_id,
    )


@router.post("", status_code=201, response_model=schemas.CreateSessionResponse)
async def create_session(body: schemas.CreateSessionRequest, request: Request):
    """Create a session. Auth: none. Rate limit: 5/min/IP, 20/hour/device."""
    ip = client_ip(request)
    if not await check_rate_limit(
        key=f"create_session:ip:{ip}", limit=5, window_seconds=60
    ):
        _error("rate_limit", "Too many sessions from this IP", status.HTTP_429_TOO_MANY_REQUESTS)
    if not await check_rate_limit(
        key=f"create_session:device:{body.device_id}", limit=20, window_seconds=3600
    ):
        _error(
            "rate_limit",
            "Too many sessions from this device",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    async with AsyncSessionLocal() as db:
        session = Session(
            room_name=room_name_for(uuid.uuid4()),
            state=SessionState.PENDING,
            app_version=body.app_version,
            app_platform=body.app_platform,
        )
        db.add(session)
        await db.flush()

        caller_identity = make_caller_identity()
        session.caller_identity = caller_identity
        code = await claim_code(db, session)
        expires_at = datetime.now(UTC) + timedelta(
            seconds=settings.join_code_ttl_seconds
        )
        session.join_code_expires_at = expires_at

        await db.commit()

        token = issue_caller_token(session.id, caller_identity)
        universal = f"https://{settings.app_link_host}/j/{code}"

        response = schemas.CreateSessionResponse(
            session_id=session.id,
            join_code=code,
            join_code_expires_at=expires_at,
            deep_link=f"{settings.deep_link_scheme}://join?code={code}",
            universal_link=universal,
            qr_payload=universal,
            caller_session_token=token,
            consent_required=True,
            consent_text_version=consent.CONSENT_TEXT_VERSION,
            consent_text=consent.CONSENT_TEXT,
        )
        metrics.SESSIONS_CREATED.labels(
            recording_enabled=str(session.recording_enabled)
        ).inc()
        return response


@router.post("/{session_id}/consent", response_model=schemas.ConsentResponse)
async def record_consent(
    session_id: uuid.UUID,
    body: schemas.ConsentRequest,
    request: Request,
    caller: CallerTokenPayload = Depends(require_caller_session),
):
    """Record the consent decision and, on acceptance, actually start the call."""
    if caller.session_id != session_id:
        _error("forbidden", "Token does not authorize this session", status.HTTP_403_FORBIDDEN)

    if not await check_rate_limit(
        key=f"consent:session:{session_id}", limit=5, window_seconds=60
    ):
        _error("rate_limit", "Too many consent attempts", status.HTTP_429_TOO_MANY_REQUESTS)

    lkapi: api.LiveKitAPI = request.app.state.lkapi

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None

        # Idempotency: return existing decision.
        existing = await db.execute(
            select(ConsentEvent.id)
            .where(ConsentEvent.session_id == session_id, ConsentEvent.role == consent.CALLER)
            .limit(1)
        )
        if existing.scalar_one_or_none() is not None:
            # The stored answer decides, not the state: webhooks change the state.
            if await consent.session_version(db, session_id, consent.CALLER) is None:
                return _declined_response(session)
            return await _consent_response(lkapi, session)

        # Clients show the text from POST /v1/sessions and send its version
        # back, so this only fails if the text changed in between.
        if body.accepted and body.consent_text_version != consent.CONSENT_TEXT_VERSION:
            raise consent.required_error()

        consent.add_event(
            db,
            request,
            accepted=body.accepted,
            version=body.consent_text_version,
            role=consent.CALLER,
            session_id=session_id,
            identity=session.caller_identity,
        )

        if not body.accepted:
            # The attempt ends here, also for a supporter who joined early.
            session.state = SessionState.CONSENT_DECLINED
            await db.commit()
            if session.support_identity:
                try:
                    await lkapi.room.delete_room(api.DeleteRoomRequest(room=session.room_name))
                except Exception as exc:  # noqa: BLE001 -- the answer is already stored
                    logger.warning("consent declined: room not closed: %s", exc)
            return _declined_response(session)

        session.state = SessionState.ACTIVE
        skip_metered = _test_skip_metered(request)
        if skip_metered:
            session.recording_enabled = False
        await _start_room(lkapi, session, dispatch_agent=not skip_metered)
        await db.commit()
        return await _consent_response(lkapi, session)


def _test_skip_metered(request: Request) -> bool:
    """Test-only: run a support session without the AI agent or recording.

    The agent (LiveKit Inference STT/LLM/TTS) and recording (egress) spend
    LiveKit Cloud's monthly quota, which on the free plan is a hard cap shared
    with real calls. Regression tests that only check calling itself send
    ``X-Test-Skip-Metered: 1`` with the service key; honoured only where test
    endpoints are enabled (ALLOW_TEST_ENDPOINTS).
    """
    return (
        settings.allow_test_endpoints
        and request.headers.get("X-Test-Skip-Metered") == "1"
        and hmac.compare_digest(request.headers.get("X-Service-Key", ""), settings.service_api_key)
    )


async def _start_room(lkapi: api.LiveKitAPI, session: Session, dispatch_agent: bool = True) -> None:
    """Create the LiveKit room, dispatch the agent, and publish metadata."""
    logger.info("_start_room: creating room %s", session.room_name)
    await lkapi.room.create_room(
        api.CreateRoomRequest(
            name=session.room_name,
            empty_timeout=settings.room_empty_timeout_seconds,
            departure_timeout=settings.room_departure_timeout_seconds,
        )
    )
    if dispatch_agent:
        logger.info("_start_room: dispatching agent for %s", session.room_name)
        await dispatch.dispatch_agent(lkapi, session)
    else:
        logger.info("_start_room: no agent for %s (test, metered features off)", session.room_name)
    logger.info("_start_room: updating room metadata for %s", session.room_name)
    await dispatch.update_room_metadata(lkapi, session)


# NOTE: LiveKit's CreateRoomRequest does not expose a max_duration field in the
# installed livekit-api 1.2.0. The spec's room_max_duration_seconds is retained
# in settings but is not currently enforced at room creation. Enforcement may be
# added via server-side agent/egress limits or a sweeper job.
def _declined_response(session: Session) -> schemas.ConsentResponse:
    return schemas.ConsentResponse(
        accepted=False,
        session_state=SessionState.CONSENT_DECLINED.value,
        livekit=None,
        recording_enabled=session.recording_enabled,
    )


async def _consent_response(lkapi: api.LiveKitAPI, session: Session) -> schemas.ConsentResponse:
    if session.state == SessionState.CONSENT_DECLINED:
        return _declined_response(session)

    if not session.caller_identity:
        _error(
            "session_not_ready",
            "Caller identity not assigned",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    assert session.caller_identity is not None

    expires_at = datetime.now(UTC) + timedelta(
        seconds=settings.livekit_token_ttl_seconds
    )
    token = build_token(
        room_name=session.room_name,
        identity=session.caller_identity,
        role=ParticipantRole.CALLER,
        display_name=None,
        session_id=session.id,
        ttl_seconds=settings.livekit_token_ttl_seconds,
    )
    return schemas.ConsentResponse(
        accepted=True,
        session_state=session.state.value,
        livekit=schemas.LiveKitCredentials(
            ws_url=settings.livekit_url,
            token=token,
            room_name=session.room_name,
            identity=session.caller_identity,
            expires_at=expires_at,
        ),
        recording_enabled=session.recording_enabled,
    )


@router.post("/join", response_model=schemas.JoinResponse)
async def join_session(
    body: schemas.JoinRequest,
    request: Request,
    support: SupportTokenPayload = Depends(require_support_user),
):
    """Support joins by code or session id. Auth: support user."""
    ip = client_ip(request)
    if not await check_rate_limit(
        key=f"join:ip:{ip}", limit=100, window_seconds=3600
    ):
        _error(
            "rate_limit",
            "Too many join attempts from this IP",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if not await check_rate_limit(
        key=f"join:user:{support.user_id}", limit=10, window_seconds=60
    ):
        _error(
            "rate_limit",
            "Too many join attempts",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )

    if (body.join_code is None) == (body.session_id is None):
        _error(
            "invalid_request",
            "Exactly one of join_code or session_id must be set",
        )

    lkapi: api.LiveKitAPI = request.app.state.lkapi

    async with AsyncSessionLocal() as db:
        if body.session_id is not None:
            session_result = await db.execute(
                select(Session)
                .where(Session.id == body.session_id)
                .where(Session.state.in_([SessionState.PENDING, SessionState.ACTIVE]))
            )
        else:
            code = normalize_code(body.join_code or "")
            if len(code) != settings.join_code_length:
                _error(
                    "code_not_found", "Invalid join code length", status.HTTP_404_NOT_FOUND
                )
            session_result = await db.execute(
                select(Session)
                .where(Session.join_code == code)
                .where(Session.state.in_([SessionState.PENDING, SessionState.ACTIVE]))
            )
        session = session_result.scalar_one_or_none()
        if session is None:
            _error("code_not_found", "Join code not found", status.HTTP_404_NOT_FOUND)
        assert session is not None

        # Session-id joins follow operator links that may outlive the 6-char
        # code, so the join-code TTL only applies to code-based joins.
        if body.session_id is None and (
            session.join_code_expires_at
            and session.join_code_expires_at < datetime.now(UTC)
        ):
            _error("code_expired", "Join code has expired", status.HTTP_410_GONE)

        if session.state not in (SessionState.PENDING, SessionState.ACTIVE):
            _error("session_not_joinable", "Session is not joinable", status.HTTP_409_CONFLICT)

        support_identity = make_support_identity(support.user_id)
        if session.support_identity and session.support_identity != support_identity:
            _error("role_occupied", "Support role is already occupied", status.HTTP_409_CONFLICT)

        # Before any change to the session: a supporter who does not agree
        # leaves no trace except the stored answer.
        await consent.check_answer(
            db,
            request,
            body.consent,
            role=consent.SUPPORT,
            session_id=session.id,
            identity=support_identity,
            display_name=body.display_name,
        )

        session.support_identity = support_identity
        session.support_user_id = support.user_id

        # If the caller has not yet consented, the session is still pending.
        # We allow support to join early so they are ready; the room only exists
        # after consent. State transitions happen via webhooks once the caller
        # connects.
        if session.state == SessionState.PENDING:
            session.state = SessionState.ACTIVE
            await _start_room(lkapi, session)
        else:
            # Ensure room metadata reflects the updated session.
            await dispatch.update_room_metadata(lkapi, session)

        # Upsert participant row. The unique index enforces one support per session.
        existing_support = await db.execute(
            select(SessionParticipant).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == ParticipantRole.SUPPORT,
            )
        )
        if existing_support.scalar_one_or_none() is not None:
            _error("role_occupied", "Support role is already occupied", status.HTTP_409_CONFLICT)

        participant = SessionParticipant(
            session_id=session.id,
            role=ParticipantRole.SUPPORT,
            identity=support_identity,
            display_name=body.display_name,
            joined_at=datetime.now(UTC),
        )
        db.add(participant)

        await db.commit()

        caller_display_name = None
        caller_result = await db.execute(
            select(SessionParticipant).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == ParticipantRole.CALLER,
            )
        )
        caller_participant = caller_result.scalar_one_or_none()
        if caller_participant:
            caller_display_name = caller_participant.display_name

        expires_at = datetime.now(UTC) + timedelta(
            seconds=settings.livekit_token_ttl_seconds
        )
        token = build_token(
            room_name=session.room_name,
            identity=support_identity,
            role=ParticipantRole.SUPPORT,
            display_name=body.display_name,
            session_id=session.id,
            ttl_seconds=settings.livekit_token_ttl_seconds,
        )

        response = schemas.JoinResponse(
            session_id=session.id,
            livekit=schemas.LiveKitCredentials(
                ws_url=settings.livekit_url,
                token=token,
                room_name=session.room_name,
                identity=support_identity,
                expires_at=expires_at,
            ),
            ai_enabled=session.ai_enabled,
            agent_mode=session.agent_mode,
            recording_enabled=session.recording_enabled,
            caller_display_name=caller_display_name,
        )
        metrics.JOINS_ATTEMPTED.labels(result="success").inc()
        return response


@router.post("/{session_id}/token/refresh", response_model=schemas.LiveKitCredentials)
async def refresh_token(
    session_id: uuid.UUID,
    request: Request,
    caller: CallerTokenPayload = Depends(require_caller_session),
):
    """Fresh LiveKit token for the same identity."""
    if caller.session_id != session_id:
        _error("forbidden", "Token does not authorize this session", status.HTTP_403_FORBIDDEN)

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        if session is None or session.caller_identity != caller.identity:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None
        assert session.caller_identity is not None

        # A token lets the caller publish, so it needs the same "yes" as the
        # first one. Any accepted version counts: a call that started under an
        # older text must survive a deploy.
        if await consent.session_version(db, session.id, consent.CALLER) is None:
            raise consent.required_error()

        expires_at = datetime.now(UTC) + timedelta(
            seconds=settings.livekit_token_ttl_seconds
        )
        token = build_token(
            room_name=session.room_name,
            identity=session.caller_identity,
            role=ParticipantRole.CALLER,
            display_name=None,
            session_id=session.id,
            ttl_seconds=settings.livekit_token_ttl_seconds,
        )
        return schemas.LiveKitCredentials(
            ws_url=settings.livekit_url,
            token=token,
            room_name=session.room_name,
            identity=session.caller_identity,
            expires_at=expires_at,
        )


@router.get("/{session_id}", response_model=schemas.SessionDetail)
async def get_session(
    session_id: uuid.UUID,
    request: Request,
):
    """Full session state. Also the agent worker's reconciliation source."""
    from ..deps import require_session_access
    await require_session_access(request, session_id)

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)

        participants_result = await db.execute(
            select(SessionParticipant).where(SessionParticipant.session_id == session_id)
        )
        participants = participants_result.scalars().all()

        recordings_result = await db.execute(
            select(Recording).where(Recording.session_id == session_id)
        )
        recordings = recordings_result.scalars().all()

        assert session is not None
        return schemas.SessionDetail(
            session_id=session.id,
            state=session.state.value,
            room_name=session.room_name,
            caller_identity=session.caller_identity,
            support_identity=session.support_identity,
            ai_enabled=session.ai_enabled,
            agent_mode=session.agent_mode,
            recording_enabled=session.recording_enabled,
            recording_allowed=session.recording_enabled
            and await consent.session_version(db, session.id, consent.CALLER) is not None,
            metadata_version=session.metadata_version,
            participants=[
                schemas.ParticipantInfo(
                    role=p.role,
                    identity=p.identity,
                    display_name=p.display_name,
                    joined_at=p.joined_at,
                    left_at=p.left_at,
                )
                for p in participants
            ],
            recordings=[
                schemas.RecordingInfo(
                    kind=r.kind,
                    role=r.role,
                    state=r.state,
                    consent_text_version=r.consent_text_version,
                    mime_type=r.mime_type,
                    duration_ms=r.duration_ms,
                    size_bytes=r.size_bytes,
                    gcs_uri=r.gcs_uri,
                )
                for r in recordings
            ],
            started_at=session.started_at,
            ended_at=session.ended_at,
        )


@router.post("/{session_id}/end", status_code=202)
async def end_session(
    session_id: uuid.UUID,
    request: Request,
    caller: CallerTokenPayload = Depends(require_caller_session),
):
    """Delete the LiveKit room, which cascades to egress and the agent job."""
    if caller.session_id != session_id:
        _error("forbidden", "Token does not authorize this session", status.HTTP_403_FORBIDDEN)

    lkapi: api.LiveKitAPI = request.app.state.lkapi

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None

        try:
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=session.room_name))
        except TwirpError as exc:
            # The room may already be gone (empty-timeout, earlier end call, or
            # never created); ending is still a success for the caller.
            if exc.status != status.HTTP_404_NOT_FOUND:
                raise
            logger.info("end_session: room %s already gone", session.room_name)
        session.state = SessionState.COMPLETED
        session.ended_at = datetime.now(UTC)
        await db.commit()

    return {"status": "ending"}


@router.delete("/{session_id}/data")
async def purge_session_data(
    session_id: uuid.UUID,
    request: Request,
    support: SupportTokenPayload = Depends(require_admin),
):
    """Purge media, transcript rows and exports. Requires an admin claim."""
    gcs_client = request.app.state.gcs_client

    async with AsyncSessionLocal() as db:
        # The lock makes a late agent voice upload wait, and then refuses it.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None

        objects_deleted = await storage.delete_session_objects(gcs_client, session_id)

        recordings_result = await db.execute(
            select(Recording).where(Recording.session_id == session_id)
        )
        for rec in recordings_result.scalars().all():
            await db.delete(rec)

        # Count utterances before deleting them for the tombstone.
        from ..models import SessionFeedback, TranscriptUtterance
        count_result = await db.execute(
            select(func.count()).where(TranscriptUtterance.session_id == session_id)
        )
        utterances_deleted = count_result.scalar() or 0
        await db.execute(
            delete(TranscriptUtterance).where(TranscriptUtterance.session_id == session_id)
        )

        await db.execute(delete(SessionFeedback).where(SessionFeedback.session_id == session_id))

        # Clear sensitive fields but keep the skeleton row.
        session.state = SessionState.PURGED
        session.join_code = None
        session.caller_identity = None
        session.support_identity = None
        session.support_user_id = None
        session.ai_enabled = False
        session.recording_enabled = False

        tombstone = DataPurge(
            session_id=session_id,
            requested_by=support.email,
            objects_deleted=objects_deleted,
            utterances_deleted=utterances_deleted,
        )
        db.add(tombstone)
        await db.commit()

    return {
        "session_id": str(session_id),
        "objects_deleted": objects_deleted,
        "utterances_deleted": utterances_deleted,
    }
