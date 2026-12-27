"""LiveKit webhook receiver.

Two non-negotiables:
  * Verify the signature before parsing the body.
  * Return 200 fast and make every handler idempotent -- LiveKit retries, and a
    duplicate ``participant_joined`` or ``track_published`` must not start a
    second egress.

Event -> action table is in docs/04-api-contract.md § webhooks.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import APIRouter, Request, Response
from livekit import api
from livekit.api.access_token import TokenVerifier
from sqlalchemy import select

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import (
    AgentEvent,
    AgentMode,
    ParticipantRole,
    Recording,
    RecordingKind,
    Session,
    SessionParticipant,
    SessionState,
)
from ..services import dispatch, egress, transcripts

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])
settings = get_settings()
logger = logging.getLogger(__name__)

# Strong references to background retry tasks; asyncio keeps only weak ones.
_background_tasks: set[asyncio.Task[None]] = set()


# (session_id, role) with a participant egress retry in flight. The join and
# each track_published can all hit the 429; one retry loop per person is enough.
_pending_participant_retries: set[tuple[uuid.UUID, ParticipantRole]] = set()


def _spawn(coro, on_done: Callable[[], None] | None = None) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    if on_done is not None:
        task.add_done_callback(lambda _t: on_done())


@router.post("/livekit")
async def livekit_webhook(request: Request) -> Response:
    """Verify, dispatch, and always return 200."""
    body_bytes = await request.body()
    auth_header = request.headers.get("Authorization", "")

    receiver = api.WebhookReceiver(
        TokenVerifier(settings.livekit_api_key, settings.livekit_api_secret)
    )
    try:
        event = receiver.receive(body_bytes.decode("utf-8"), auth_header)
    except Exception as exc:  # noqa: BLE001
        logger.warning("LiveKit webhook verification failed: %s", exc)
        return Response(status_code=200)

    try:
        await _dispatch(request, event)
    except Exception:  # noqa: BLE001
        logger.exception("LiveKit webhook handler failed: event=%s", event.event)

    return Response(status_code=200)


async def _dispatch(request: Request, event) -> None:
    handlers = {
        "room_started": _handle_room_started,
        "participant_joined": _handle_participant_joined,
        "track_published": _handle_track_published,
        "track_unpublished": _handle_track_unpublished,
        "participant_left": _handle_participant_left,
        "egress_started": _handle_egress,
        "egress_updated": _handle_egress,
        "egress_ended": _handle_egress,
        "room_finished": _handle_room_finished,
    }
    handler = handlers.get(event.event)
    if handler is None:
        return
    await handler(request, event)


async def _session_by_room(room_name: str) -> Session | None:
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Session).where(Session.room_name == room_name))
        return result.scalar_one_or_none()


def _role_for_identity(session: Session, identity: str) -> ParticipantRole | None:
    if identity == session.caller_identity:
        return ParticipantRole.CALLER
    if identity == session.support_identity:
        return ParticipantRole.SUPPORT
    if identity == "agent":
        return ParticipantRole.AGENT
    return None


async def _ensure_participant_egress(
    request: Request, session: Session, role: ParticipantRole, identity: str
) -> None:
    """Start the person's Participant Egress if it is not running yet.

    On LiveKit's concurrent-egress limit (429), retry in the background: the
    triggering webhook does not fire again, so without a retry the recording
    is lost. Other errors are logged; the next ``track_published`` tries again.
    """
    lkapi = request.app.state.lkapi
    try:
        await egress.start_participant_egress(lkapi, session, role, identity)
    except Exception as exc:  # noqa: BLE001
        if egress.is_concurrency_limit(exc):
            key = (session.id, role)
            if key in _pending_participant_retries:
                return
            _pending_participant_retries.add(key)
            _spawn(
                egress.start_participant_egress_with_retry(lkapi, session.id, role, identity),
                on_done=lambda: _pending_participant_retries.discard(key),
            )
        else:
            logger.exception("start_participant_egress failed for %s", role.value)


async def _handle_room_started(request: Request, event) -> None:
    room_name = event.room.name
    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return
        if session.state != SessionState.ACTIVE:
            session.state = SessionState.ACTIVE
            await db.commit()


async def _handle_participant_joined(request: Request, event) -> None:
    room_name = event.room.name
    identity = event.participant.identity
    display_name = event.participant.name or None

    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return

        role = _role_for_identity(session, identity)
        if role is None:
            return

        result = await db.execute(
            select(SessionParticipant).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == role,
            )
        )
        participant = result.scalar_one_or_none()
        now = datetime.now(UTC)
        if participant is None:
            participant = SessionParticipant(
                session_id=session.id,
                role=role,
                identity=identity,
                display_name=display_name,
                joined_at=now,
            )
            db.add(participant)
        else:
            participant.joined_at = now
            participant.left_at = None
            if display_name:
                participant.display_name = display_name

        if session.started_at is None:
            session.started_at = now

        changed_mode = False
        if role == ParticipantRole.SUPPORT and session.agent_mode == AgentMode.SOLO:
            old_mode = session.agent_mode
            session.agent_mode = AgentMode.ASSISTED
            session.metadata_version += 1
            db.add(
                AgentEvent(
                    session_id=session.id,
                    event_type="mode_changed",
                    actor="system",
                    payload={"old": old_mode.value, "new": AgentMode.ASSISTED.value},
                )
            )
            changed_mode = True

        await db.commit()

        if changed_mode:
            try:
                await dispatch.update_room_metadata(request.app.state.lkapi, session)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to update room metadata on support join")

        # Start recording this person as early as possible: a Participant
        # Egress needs no track SID, and an early start leaves the 429 retry
        # the most time before the call ends.
        if role in egress.HUMAN_ROLES and session.recording_enabled:
            await _ensure_participant_egress(request, session, role, identity)


async def _handle_track_published(request: Request, event) -> None:
    room_name = event.room.name
    identity = event.participant.identity
    track = event.track

    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return

        if not session.recording_enabled:
            return

        role = _role_for_identity(session, identity)
        if role == ParticipantRole.AGENT or role is None:
            return

        track_type = track.type
        if track_type == api.TrackType.DATA:
            return

        # Normally already started on participant_joined; this is the
        # idempotent fallback (missed join webhook, failed start, rejoin).
        await _ensure_participant_egress(request, session, role, identity)

        # Start room composite once both humans have a recording row (started
        # on join) or this event supplies the second role.
        composite_result = await db.execute(
            select(Recording).where(
                Recording.session_id == session.id,
                Recording.kind == RecordingKind.ROOM_COMPOSITE,
            )
        )
        if composite_result.scalar_one_or_none() is not None:
            return

        human_roles = {
            row[0]
            for row in (
                await db.execute(
                    select(Recording.role)
                    .where(Recording.session_id == session.id)
                    .where(
                        Recording.role.in_(
                            [ParticipantRole.CALLER, ParticipantRole.SUPPORT]
                        )
                    )
                    .distinct()
                )
            ).all()
        }
        # This event proves its role published a track, even when the egress
        # row has no role yet (an early egress webhook created it) or the
        # participant egress start is still being retried.
        human_roles.add(role)
        if ParticipantRole.CALLER in human_roles and ParticipantRole.SUPPORT in human_roles:
            try:
                await egress.start_room_composite_egress(request.app.state.lkapi, session)
            except Exception as exc:  # noqa: BLE001
                if egress.is_concurrency_limit(exc):
                    _spawn(
                        egress.start_room_composite_egress_with_retry(
                            request.app.state.lkapi, session.id
                        )
                    )
                else:
                    logger.exception("start_room_composite_egress failed")


async def _handle_track_unpublished(request: Request, event) -> None:
    return


async def _handle_participant_left(request: Request, event) -> None:
    room_name = event.room.name
    identity = event.participant.identity

    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return

        role = _role_for_identity(session, identity)
        if role is None:
            return

        result = await db.execute(
            select(SessionParticipant).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == role,
            )
        )
        participant = result.scalar_one_or_none()
        if participant is not None:
            participant.left_at = datetime.now(UTC)

        is_human = role in (ParticipantRole.CALLER, ParticipantRole.SUPPORT)
        if is_human and session.agent_mode != AgentMode.WRAP_UP:
            old_mode = session.agent_mode
            session.agent_mode = AgentMode.WRAP_UP
            session.metadata_version += 1
            db.add(
                AgentEvent(
                    session_id=session.id,
                    event_type="mode_changed",
                    actor="system",
                    payload={"old": old_mode.value, "new": AgentMode.WRAP_UP.value},
                )
            )
            await db.commit()
            try:
                await dispatch.update_room_metadata(request.app.state.lkapi, session)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to update room metadata on participant left")
        else:
            await db.commit()


async def _handle_egress(request: Request, event) -> None:
    info = event.egress_info
    if info is None:
        return

    async with AsyncSessionLocal() as db:
        # Resolve the session first; egress events without a known room are dropped.
        session_result = await db.execute(
            select(Session).where(Session.room_name == info.room_name)
        )
        session = session_result.scalar_one_or_none()
        if session is None:
            return
        await egress.apply_egress_info(db, session.id, info)
        await db.commit()


async def _handle_room_finished(request: Request, event) -> None:
    room_name = event.room.name
    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return

        session.ended_at = datetime.now(UTC)
        session.state = SessionState.COMPLETED
        await db.commit()

        try:
            await transcripts.export_transcript(db, request.app.state.gcs_client, session)
        except Exception:  # noqa: BLE001
            logger.exception("Transcript export failed for session %s", session.id)
