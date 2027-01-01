"""Session lifecycle endpoints. Contract: docs/04-api-contract.md."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials
from livekit import api
from livekit.api.twirp_client import TwirpError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import metrics, schemas
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..deps import (
    CallerTokenPayload,
    SupportTokenPayload,
    bearer_from_request,
    is_service_key,
    issue_caller_token,
    optional_support_user,
    require_admin,
    require_caller_session,
    security,
)
from ..models import (
    ConsentEvent,
    DataPurge,
    Recording,
    Session,
    SessionParticipant,
    SessionState,
    SupportRequest,
)
from ..services import consent, dispatch, egress, join_guard, room_people, storage
from ..services.livekit_tokens import (
    ParticipantRole,
    build_token,
    make_caller_identity,
    make_support_identity,
    make_unverified_support_identity,
    room_name_for,
)
from ..services.names import require_name, require_unverified_name
from ..services.rate_limit import check_rate_limit, client_ip
from ..services.room_codes import claim_code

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
        join_without_sign_in=not await join_guard.sign_in_required(),
    )


@router.post("", status_code=201, response_model=schemas.CreateSessionResponse)
async def create_session(body: schemas.CreateSessionRequest, request: Request):
    """Create a session. Auth: none, but a name is necessary.
    Rate limit: 5/min/IP, 20/hour/device."""
    name = require_name(body.display_name)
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
            caller_name=name,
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

        if session.ended_at is not None or session.state in (
            SessionState.COMPLETED,
            SessionState.FAILED,
            SessionState.PURGED,
        ):
            _error("call_ended", "The call has ended", status.HTTP_410_GONE)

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
            display_name=session.caller_name,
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
        and is_service_key(request.headers.get("X-Service-Key"))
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
        display_name=session.caller_name,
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


def _hash_support_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _support_credentials(session: Session, name: str | None) -> schemas.LiveKitCredentials:
    assert session.support_identity is not None
    ttl = settings.livekit_token_ttl_seconds
    return schemas.LiveKitCredentials(
        ws_url=settings.livekit_url,
        token=build_token(
            room_name=session.room_name,
            identity=session.support_identity,
            role=ParticipantRole.SUPPORT,
            display_name=name,
            session_id=session.id,
            ttl_seconds=ttl,
            verified=session.support_user_id is not None,
            # Without sign-in: silent until the caller heard who joined.
            can_publish=session.support_user_id is not None,
        ),
        room_name=session.room_name,
        identity=session.support_identity,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
    )


def _join_response(session: Session, name: str | None, token: str) -> schemas.JoinResponse:
    return schemas.JoinResponse(
        session_id=session.id,
        livekit=_support_credentials(session, name),
        ai_enabled=session.ai_enabled,
        agent_mode=session.agent_mode,
        recording_enabled=session.recording_enabled,
        caller_display_name=session.caller_name,
        verified=session.support_user_id is not None,
        support_session_token=token,
    )


async def _joined_before(
    db: AsyncSession,
    session: Session,
    support: SupportTokenPayload | None,
    device_secret: str | None,
) -> SessionParticipant | None:
    """The supporter of the call, if the same device sends the join again."""
    if (
        device_secret is None
        or session.support_token_hash is None
        or session.ended_at is not None
        or session.support_user_id != (support.user_id if support is not None else None)
        or not hmac.compare_digest(session.support_token_hash, _hash_support_token(device_secret))
        or await consent.session_version(db, session.id, consent.SUPPORT) is None
    ):
        return None
    result = await db.execute(
        select(SessionParticipant).where(
            SessionParticipant.session_id == session.id,
            SessionParticipant.role == ParticipantRole.SUPPORT,
        )
    )
    return result.scalar_one_or_none()


def _caller_not_ready() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error": {
                "code": "caller_not_ready",
                "message": "The caller or the assistant is not in the call yet. Wait a "
                "moment and try again, or sign in with Google.",
                "details": {},
            }
        },
    )


async def _check_unverified_join(lkapi: api.LiveKitAPI, session_id: uuid.UUID) -> None:
    """The caller must hear who joins (docs/08). A signed-in supporter can still
    join early or without the agent.

    Runs before the join takes the row lock: many requests with one right code
    must not hold database connections while LiveKit answers.
    """
    if not await check_rate_limit(
        key=f"join-guest:session:{session_id}", limit=20, window_seconds=60
    ):
        _error("rate_limit", "Too many join attempts for this call",
               status.HTTP_429_TOO_MANY_REQUESTS)
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
    if (
        session is None
        or session.state != SessionState.ACTIVE
        or not await room_people.caller_can_hear_the_agent(
            lkapi, session.room_name, session.caller_identity
        )
    ):
        _caller_not_ready()


@router.post("/join", response_model=schemas.JoinResponse)
async def join_session(
    body: schemas.JoinRequest,
    request: Request,
    support: SupportTokenPayload | None = Depends(optional_support_user),
):
    """A supporter joins one call.

    With ``join_code``: no sign-in is necessary, but a name is. The first
    supporter uses up the code (services/join_guard.py has the limits). With
    ``session_id``: auth support user.
    """
    if support is None and body.session_id is not None:
        _error("sign_in_required", "Sign in with Google to join by this link",
               status.HTTP_401_UNAUTHORIZED)

    ip = client_ip(request)
    # Separate counters: people without sign-in must not use up the limit of
    # signed-in supporters behind the same address.
    if not await check_rate_limit(
        key=f"join:ip:{ip}" if support else f"join-guest:ip:{ip}", limit=100, window_seconds=3600
    ):
        _error(
            "rate_limit",
            "Too many join attempts from this IP",
            status.HTTP_429_TOO_MANY_REQUESTS,
        )
    if support is not None and not await check_rate_limit(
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

    if support is None:
        name = require_unverified_name(body.display_name)
    else:
        # Older apps send no name; the account has one.
        name = require_name(
            body.display_name, support.display_name, support.email.partition("@")[0]
        )

    lkapi: api.LiveKitAPI = request.app.state.lkapi
    session_id = body.session_id
    if session_id is None:
        session_id = await join_guard.look_up(
            body.join_code or "",
            ip,
            signed_in=support is not None,
            token_hash=_hash_support_token(body.device_secret) if body.device_secret else None,
        )

    if support is None:
        await _check_unverified_join(lkapi, session_id)
        if body.consent is None:
            raise consent.required_error()

    async with AsyncSessionLocal() as db:
        # The lock decides between two supporters with the same code: the second
        # one waits here and then sees that the code is used.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None or session.state not in (SessionState.PENDING, SessionState.ACTIVE):
            _error("code_not_found", "Join code not found", status.HTTP_404_NOT_FOUND)
        assert session is not None
        if session.support_identity is not None:
            person = await _joined_before(db, session, support, body.device_secret)
            if person is None:
                _error(
                    "role_occupied", "Support role is already occupied", status.HTTP_409_CONFLICT
                )
            assert person is not None and body.device_secret is not None
            return _join_response(session, person.display_name, body.device_secret)

        support_identity = (
            make_support_identity(support.user_id)
            if support is not None
            else make_unverified_support_identity()
        )

        # Before any change to the session: a supporter who does not agree
        # leaves no trace except the stored answer, and the code stays valid.
        await consent.check_answer(
            db,
            request,
            body.consent,
            role=consent.SUPPORT,
            session_id=session.id,
            identity=support_identity,
            display_name=name,
        )

        support_token = body.device_secret or secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        session.support_identity = support_identity
        session.support_user_id = support.user_id if support is not None else None
        session.support_token_hash = _hash_support_token(support_token)
        session.join_code_used_at = now
        # The unique index also enforces one support per session.
        db.add(
            SessionParticipant(
                session_id=session.id,
                role=ParticipantRole.SUPPORT,
                identity=support_identity,
                display_name=name,
                verified=support is not None,
                joined_at=now,
            )
        )
        await db.flush()

        # If the caller has not yet consented, the session is still pending.
        # We allow signed-in support to join early so they are ready; the room
        # only exists after consent. State transitions happen via webhooks once
        # the caller connects.
        if session.state == SessionState.PENDING:
            session.state = SessionState.ACTIVE
            await _start_room(lkapi, session)

        # Commit before the answer of LiveKit is necessary: other requests wait for
        # this row.
        await db.commit()
        metrics.JOINS_ATTEMPTED.labels(result="success").inc()
        response = _join_response(session, name, support_token)

    try:
        await dispatch.update_room_metadata(lkapi, session)
    except Exception as exc:  # noqa: BLE001 -- the agent reads the session again by itself
        logger.warning("room metadata not updated after a support join: %s", exc)
    return response


@router.post("/{session_id}/support/reconnect", response_model=schemas.LiveKitCredentials)
async def reconnect_support(session_id: uuid.UUID, request: Request):
    """New LiveKit token for the supporter's device, for the same identity.

    Auth: the ``support_session_token`` from the join, as the bearer token. It
    works only while the call is on.
    """
    token = bearer_from_request(request) or ""
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        if (
            session is None
            or session.support_token_hash is None
            or not hmac.compare_digest(session.support_token_hash, _hash_support_token(token))
        ):
            _error("unauthorized", "This device cannot reconnect to the call",
                   status.HTTP_401_UNAUTHORIZED)
        assert session is not None
        if session.state != SessionState.ACTIVE or session.ended_at is not None:
            _error("call_ended", "The call has ended", status.HTTP_410_GONE)
    # Only after the check of the token: nobody else can use up this limit. Not inside
    # the block above: the limit uses its own database connection.
    if not await check_rate_limit(
        key=f"support-reconnect:{session_id}", limit=10, window_seconds=60
    ):
        _error("rate_limit", "Too many new connections. Wait a minute and try again.",
               status.HTTP_429_TOO_MANY_REQUESTS)
    async with AsyncSessionLocal() as db:
        if await consent.session_version(db, session.id, consent.SUPPORT) is None:
            raise consent.required_error()
        result = await db.execute(
            select(SessionParticipant.display_name).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == ParticipantRole.SUPPORT,
            )
        )
        name = result.scalar_one_or_none()
    # Also without the agent in the room: the token of a supporter without sign-in
    # permits only listening, until the agent is back and repeats the notice.
    return _support_credentials(session, name)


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

        if session.ended_at is not None:
            _error("call_ended", "The call has ended", status.HTTP_410_GONE)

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
            display_name=session.caller_name,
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
        asked = await db.get(SupportRequest, session_id)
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
            support_alerted_at=(
                asked.alerted_at if asked is not None and session.support_identity is None else None
            ),
            participants=[
                schemas.ParticipantInfo(
                    role=p.role,
                    identity=p.identity,
                    display_name=p.display_name,
                    verified=p.verified,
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
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Delete the LiveKit room, which cascades to egress and the agent job.

    Auth: the caller, or the service key when the caller asks the agent to end
    the call.
    """
    if not is_service_key(request.headers.get("X-Service-Key")):
        caller = require_caller_session(credentials)
        if caller.session_id != session_id:
            _error("forbidden", "Token does not authorize this session", status.HTTP_403_FORBIDDEN)

    lkapi: api.LiveKitAPI = request.app.state.lkapi

    async with AsyncSessionLocal() as db:
        # The lock: a purge at the same moment must not be undone.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None

        # First the state: nobody can come back while the room closes. PURGED stays: it
        # keeps late words of the caller out.
        if session.state != SessionState.PURGED:
            session.state = SessionState.COMPLETED
            session.ended_at = datetime.now(UTC)
        await db.commit()

        try:
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=session.room_name))
        except TwirpError as exc:
            # The room may already be gone (empty-timeout, earlier end call, or
            # never created); ending is still a success for the caller.
            if exc.status != status.HTTP_404_NOT_FOUND:
                raise
            logger.info("end_session: room %s already gone", session.room_name)

    return {"status": "ending"}


@router.delete("/{session_id}/data")
async def purge_session_data(
    session_id: uuid.UUID,
    request: Request,
    support: SupportTokenPayload = Depends(require_admin),
):
    """Purge media, transcript rows and exports. Requires an admin claim.

    Refused while the call is active or a recording is not saved yet: LiveKit would
    write the file after the delete (#2793)."""
    gcs_client = request.app.state.gcs_client
    # The end event of a recording can be lost. That must not block the purge.
    await egress.reconcile_recordings(request.app.state.lkapi, session_id)

    async with AsyncSessionLocal() as db:
        await egress.lock_all_starts(db, session_id)
        # The lock makes a late agent voice upload wait, and then refuses it.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None:
            _error("not_found", "Session not found", status.HTTP_404_NOT_FOUND)
        assert session is not None
        if session.state == SessionState.ACTIVE:
            _error(
                "session_active",
                "The call is active. End the call first, then delete its data.",
                status.HTTP_409_CONFLICT,
            )
        if await egress.is_recording(db, session_id):
            _error(
                "recording_not_saved",
                "The call is over, but a recording is not saved yet. Try again in a few minutes.",
                status.HTTP_409_CONFLICT,
            )

        objects_deleted = await storage.delete_session_objects(gcs_client, session_id)

        recordings_result = await db.execute(
            select(Recording).where(Recording.session_id == session_id)
        )
        for rec in recordings_result.scalars().all():
            await db.delete(rec)

        # Count utterances before deleting them for the tombstone.
        from ..models import (
            AgentEvent,
            AppointmentRequest,
            SessionFeedback,
            TranscriptUtterance,
        )
        from ..services.responsibility import EVENT_TYPES
        count_result = await db.execute(
            select(func.count()).where(TranscriptUtterance.session_id == session_id)
        )
        utterances_deleted = count_result.scalar() or 0
        await db.execute(
            delete(TranscriptUtterance).where(TranscriptUtterance.session_id == session_id)
        )

        await db.execute(delete(SessionFeedback).where(SessionFeedback.session_id == session_id))
        # An email that is not sent yet does not go out.
        await db.execute(
            delete(AppointmentRequest).where(AppointmentRequest.session_id == session_id)
        )
        # These events have the words of the caller. The other events have none.
        await db.execute(
            delete(AgentEvent).where(
                AgentEvent.session_id == session_id, AgentEvent.event_type.in_(EVENT_TYPES)
            )
        )

        # Clear sensitive fields but keep the skeleton row.
        session.state = SessionState.PURGED
        session.join_code = None
        session.caller_name = None
        session.support_token_hash = None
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
