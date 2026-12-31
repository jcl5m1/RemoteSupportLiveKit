"""LiveKit webhook receiver.

Two non-negotiables:
  * Verify the signature before parsing the body.
  * Return 200 fast and make every handler idempotent -- LiveKit retries, and a
    duplicate ``participant_joined`` or ``track_published`` must not start a
    second egress. A recording starts in the background: LiveKit repeats an event
    that got no answer, and holds the later events of the room (#2756).

Event -> action table is in docs/04-api-contract.md § webhooks.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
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
from ..services import agent_watch, consent, dispatch, egress, failures, room_people, transcripts
from ..services.livekit_tokens import UNVERIFIED_SUPPORT_PREFIX, is_agent_identity

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])
settings = get_settings()
logger = logging.getLogger(__name__)

# Strong references to background retry tasks; asyncio keeps only weak ones.
_background_tasks: set[asyncio.Task[None]] = set()


# (session_id, role) with a participant egress retry in flight. The join and
# each track_published can all hit the 429; one retry loop per person is enough.
_pending_participant_retries: set[tuple[uuid.UUID, ParticipantRole]] = set()


@dataclass
class _Start:
    """The start of one person's recording that runs now."""

    identity: str
    published: bool  # the person sends a track: the composite can start
    again: bool = False  # an event came during the start: look one time more
    task: asyncio.Task[None] | None = None


# The new tries of a start that failed, if no event comes: for a short error of the
# database or of LiveKit.
START_AGAIN_DELAYS = (2.0, 10.0)
_starting: dict[tuple[uuid.UUID, ParticipantRole], _Start] = {}


def _spawn(coro, on_done: Callable[[], None] | None = None) -> asyncio.Task[None]:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    if on_done is not None:
        task.add_done_callback(lambda _t: on_done())
    return task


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
        "participant_connection_aborted": _handle_connection_aborted,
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
    if is_agent_identity(identity):
        return ParticipantRole.AGENT
    return None


def _joined_at(participant) -> datetime:
    """When LiveKit saw the join. Not the time of this request: LiveKit sends a
    webhook again when the answer is slow, and queues the ones behind it."""
    ms = getattr(participant, "joined_at_ms", 0) or getattr(participant, "joined_at", 0) * 1000
    return datetime.fromtimestamp(ms / 1000, UTC) if ms else datetime.now(UTC)


async def _is_here(db, session: Session, role: ParticipantRole) -> bool:
    person = await db.scalar(
        select(SessionParticipant).where(
            SessionParticipant.session_id == session.id, SessionParticipant.role == role
        )
    )
    return person is not None and person.left_at is None


async def _mode_for_people(db, session: Session) -> AgentMode:
    """As the agent does it (agent/main.py): the caller alone, or with a supporter, or
    nobody to talk to."""
    if not await _is_here(db, session, ParticipantRole.CALLER):
        return AgentMode.WRAP_UP
    if await _is_here(db, session, ParticipantRole.SUPPORT):
        return AgentMode.ASSISTED
    return AgentMode.SOLO


def _event_time(event) -> datetime:
    created = getattr(event, "created_at", 0)
    return datetime.fromtimestamp(created, UTC) if created else datetime.now(UTC)


def _start_recording(
    lkapi: api.LiveKitAPI,
    session_id: uuid.UUID,
    role: ParticipantRole,
    identity: str,
    *,
    published: bool,
) -> None:
    """Start the recording in the background. One start at a time for each person: an
    event during a start is not lost, it makes the start look again."""
    key = (session_id, role)
    start = _starting.get(key)
    if start is not None:
        start.identity = identity
        start.published = start.published or published
        start.again = True
        return
    start = _starting[key] = _Start(identity, published)
    start.task = _spawn(_run_start(lkapi, session_id, role, start))


async def _run_start(
    lkapi: api.LiveKitAPI, session_id: uuid.UUID, role: ParticipantRole, start: _Start
) -> None:
    delays = list(START_AGAIN_DELAYS)
    try:
        while True:
            start.again = False
            if not await _start_once(lkapi, session_id, role, start) and delays:
                await asyncio.sleep(delays.pop(0))
            elif not start.again:
                return
    finally:  # no await since the check of ``again``: no event gets lost
        del _starting[(session_id, role)]


async def _start_once(
    lkapi: api.LiveKitAPI, session_id: uuid.UUID, role: ParticipantRole, start: _Start
) -> bool:
    """False: try again. The failure log has the reason until a later try works."""
    try:
        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
        if session is None or not session.recording_enabled or session.ended_at is not None:
            return True
        started = await _ensure_participant_egress(lkapi, session, role, start.identity)
        if start.published:
            started = await _ensure_composite(lkapi, session, role) and started
        return started
    except Exception as exc:  # noqa: BLE001 -- the database
        logger.exception("start of the recording failed for %s", role.value)
        await failures.recording_refused(session_id, RecordingKind.PARTICIPANT, role, exc)
        return False


async def finish_starts(seconds: float) -> None:
    """Before the backend stops: let the starts that run now save their rows."""
    if tasks := [start.task for start in _starting.values() if start.task is not None]:
        _, late = await asyncio.wait(tasks, timeout=seconds)
        if late:
            logger.error("%d start(s) of a recording did not finish before the stop", len(late))


async def _with_retry(work: Callable[[], Awaitable[None]]) -> Exception | None:
    """The last error, or None if a try worked."""
    last: Exception | None = None
    for delay in (0.0, *egress.START_RETRY_DELAYS):
        await asyncio.sleep(delay)
        try:
            await work()
            return None
        except Exception as exc:  # noqa: BLE001
            logger.warning("check of the recordings failed: %s", failures.error_code(exc))
            last = exc
    return last


async def resume_recordings(lkapi: api.LiveKitAPI) -> None:
    """After a start of the backend: record the people whose start got lost with the
    old process. LiveKit does not send their events again."""
    calls: dict[uuid.UUID, str] = {}

    async def find() -> None:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(Session.id, Session.room_name)
                .join(SessionParticipant, SessionParticipant.session_id == Session.id)
                .where(
                    Session.state == SessionState.ACTIVE,
                    Session.ended_at.is_(None),
                    Session.recording_enabled.is_(True),
                    SessionParticipant.role.in_(egress.HUMAN_ROLES),
                    SessionParticipant.left_at.is_(None),
                )
            )
            calls.update((session_id, room_name) for session_id, room_name in rows)

    if await _with_retry(find) is not None:
        logger.error("no check of the recordings after the start: no database")
    await asyncio.gather(*(_resume_call(lkapi, *call) for call in calls.items()))


async def _resume_call(lkapi: api.LiveKitAPI, session_id: uuid.UUID, room_name: str) -> None:
    exc = await _with_retry(lambda: _resume_room(lkapi, session_id, room_name))
    if exc is None or settings.recorder_mode == "own":
        return  # own: our recorder records, and recorder.py logs its failures
    async with AsyncSessionLocal() as db:
        recorded = await db.scalars(
            select(Recording.role).where(
                Recording.session_id == session_id,
                Recording.kind == RecordingKind.PARTICIPANT,
                Recording.state.in_(egress.IN_PROGRESS_STATES),
            )
        )
        here = await db.scalars(
            select(SessionParticipant.role).where(
                SessionParticipant.session_id == session_id,
                SessionParticipant.role.in_(egress.HUMAN_ROLES),
                SessionParticipant.left_at.is_(None),
            )
        )
        missing = [
            role
            for role in set(here) - set(recorded)
            if await consent.session_version(db, session_id, role.value)
        ]
    for role in missing:
        await failures.recording_refused(session_id, RecordingKind.PARTICIPANT, role, exc)


async def _resume_room(lkapi: api.LiveKitAPI, session_id: uuid.UUID, room_name: str) -> None:
    """Start each recording that is missing for the people who are in the room."""
    try:
        people = await lkapi.room.list_participants(
            api.ListParticipantsRequest(room=room_name)
        )
    except api.ServerError as exc:
        if exc.code == api.ServerErrorCode.NOT_FOUND:
            return  # the call is over
        raise
    # The old process can stop between LiveKit's yes and the row. Without this, the
    # person gets two recordings.
    async with AsyncSessionLocal() as db:
        await egress.adopt_running(lkapi, db, session_id, room_name)
        await db.commit()
    session = await _session_by_room(room_name)
    if session is None:
        return
    for person in people.participants:
        role = _role_for_identity(session, person.identity)
        if role not in egress.HUMAN_ROLES:
            continue
        published = any(track.type != api.TrackType.DATA for track in person.tracks)
        if published or not person.identity.startswith(UNVERIFIED_SUPPORT_PREFIX):
            _start_recording(lkapi, session_id, role, person.identity, published=published)


async def _ensure_participant_egress(
    lkapi: api.LiveKitAPI, session: Session, role: ParticipantRole, identity: str
) -> bool:
    """Start the person's Participant Egress if it is not running yet. False: it failed.

    On LiveKit's concurrent-egress limit (429), retry in the background: the
    triggering webhook does not fire again, so without a retry the recording
    is lost. Other errors are logged, and ``_run_start`` tries again.
    """
    if settings.recorder_mode == "own":
        return True  # our recorder; recorder.watch starts the egress if it fails
    try:
        await egress.start_participant_egress(lkapi, session, role, identity)
    except Exception as exc:  # noqa: BLE001
        if egress.is_concurrency_limit(exc):
            key = (session.id, role)
            if key in _pending_participant_retries:
                return True
            _pending_participant_retries.add(key)
            # Now, not after the retries: the call can end before. A start that works
            # removes it.
            await failures.recording_refused(session.id, RecordingKind.PARTICIPANT, role, exc)
            _spawn(
                egress.start_participant_egress_with_retry(lkapi, session.id, role, identity),
                on_done=lambda: _pending_participant_retries.discard(key),
            )
        else:
            logger.exception("start_participant_egress failed for %s", role.value)
            await failures.recording_refused(session.id, RecordingKind.PARTICIPANT, role, exc)
            return False
    return True


async def _ensure_composite(
    lkapi: api.LiveKitAPI, session: Session, role: ParticipantRole
) -> bool:
    """Start the room composite once both humans have a recording row (started on
    join). False: it failed. ``role`` sends a track, so it counts also without a row:
    an early egress webhook can make the row without a role, and a start can still be
    retried."""
    if not failures.egress_makes_composite():
        return True
    async with AsyncSessionLocal() as db:
        roles = set(
            await db.scalars(
                select(Recording.role)
                .where(
                    Recording.session_id == session.id,
                    Recording.role.in_(egress.HUMAN_ROLES),
                )
                .distinct()
            )
        )
    if not roles | {role} >= set(egress.HUMAN_ROLES):
        return True
    try:
        await egress.start_room_composite_egress(lkapi, session)
    except Exception as exc:  # noqa: BLE001
        await failures.recording_refused(session.id, RecordingKind.ROOM_COMPOSITE, None, exc)
        if not egress.is_concurrency_limit(exc):
            logger.exception("start_room_composite_egress failed")
            return False
        _spawn(egress.start_room_composite_egress_with_retry(lkapi, session.id))
    return True


async def _handle_room_started(request: Request, event) -> None:
    room_name = event.room.name
    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session.id)
        if session is None:
            return
        if session.state == SessionState.PENDING:
            session.state = SessionState.ACTIVE
            await db.commit()
        elif session.state != SessionState.ACTIVE or session.ended_at is not None:
            # A person with a room token that is still valid made the room again
            # after the end of the call (#2624). The call stays ended.
            logger.warning("room_started after the end of session %s: close it", session.id)
            await request.app.state.lkapi.room.delete_room(
                api.DeleteRoomRequest(room=room_name)
            )


async def _silence_without_agent(
    lkapi: api.LiveKitAPI, room_name: str, identity: str
) -> None:
    """LiveKit gives a client a new token with its present permissions. So after the
    notice, a supporter without sign-in can come back with the right to speak. The
    agent takes it away at each join (agent/join_notice.py). Without an agent, do it
    here; the next agent gives it back after its notice."""
    try:
        if room_people.has_agent(await room_people.identities(lkapi, room_name)):
            return
        await room_people.set_right_to_speak(lkapi, room_name, identity, False)
    except Exception as exc:  # noqa: BLE001 -- the person or the room can be gone
        logger.warning("could not silence the supporter: %s", exc)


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
        if identity.startswith(UNVERIFIED_SUPPORT_PREFIX):
            await _silence_without_agent(request.app.state.lkapi, room_name, identity)

        result = await db.execute(
            select(SessionParticipant).where(
                SessionParticipant.session_id == session.id,
                SessionParticipant.role == role,
            )
        )
        participant = result.scalar_one_or_none()
        now = _joined_at(event.participant)
        if participant is None:
            participant = SessionParticipant(
                session_id=session.id,
                role=role,
                identity=identity,
                display_name=display_name,
                joined_at=now,
            )
            db.add(participant)
        elif participant.joined_at != now:  # a rejoin, not a repeated webhook
            participant.identity = identity
            participant.joined_at = now
            participant.left_at = None
            if display_name:
                participant.display_name = display_name

        # The transcript zero point is the first human, not the agent.
        if session.started_at is None and role in egress.HUMAN_ROLES:
            session.started_at = now

        changed_mode = False
        new_mode = session.agent_mode
        if role == ParticipantRole.SUPPORT and session.agent_mode == AgentMode.SOLO:
            new_mode = AgentMode.ASSISTED
        elif role in egress.HUMAN_ROLES and session.agent_mode == AgentMode.WRAP_UP:
            await db.flush()
            new_mode = await _mode_for_people(db, session)  # a person is back (#2718)
        if new_mode != session.agent_mode:
            old_mode = session.agent_mode
            session.agent_mode = new_mode
            session.metadata_version += 1
            db.add(
                AgentEvent(
                    session_id=session.id,
                    event_type="mode_changed",
                    actor="system",
                    payload={"old": old_mode.value, "new": new_mode.value},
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
        # Not for a supporter without sign-in: they can send nothing before the notice
        # to the caller, and then ``track_published`` starts it.
        silent = identity.startswith(UNVERIFIED_SUPPORT_PREFIX)
        if role in egress.HUMAN_ROLES and session.recording_enabled and not silent:
            _start_recording(
                request.app.state.lkapi, session.id, role, identity, published=False
            )


async def _handle_track_published(request: Request, event) -> None:
    room_name = event.room.name
    identity = event.participant.identity
    track = event.track

    session = await _session_by_room(room_name)
    if session is None or not session.recording_enabled:
        return
    role = _role_for_identity(session, identity)
    if role not in egress.HUMAN_ROLES or track.type == api.TrackType.DATA:
        return

    # Normally already started on participant_joined; this is the idempotent
    # fallback (missed join webhook, failed start, rejoin).
    _start_recording(request.app.state.lkapi, session.id, role, identity, published=True)


async def _handle_track_unpublished(request: Request, event) -> None:
    return


async def _handle_participant_left(request: Request, event) -> None:
    room_name = event.room.name
    identity = event.participant.identity

    session = await _session_by_room(room_name)
    if session is None:
        return
    if is_agent_identity(identity) and (session.support_identity or "").startswith(
        UNVERIFIED_SUPPORT_PREFIX
    ):
        await agent_watch.agent_left(request.app.state.lkapi, session, identity)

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
        if participant is None:
            # LiveKit drops a join webhook that waited too long.
            participant = SessionParticipant(
                session_id=session.id,
                role=role,
                identity=identity,
                display_name=event.participant.name or None,
                joined_at=_joined_at(event.participant),
            )
            db.add(participant)
        # The end of an old connection can be reported after the start of the next
        # one. Each agent job has its own identity.
        old = (
            participant.identity != identity
            if role is ParticipantRole.AGENT
            else participant.joined_at is not None
            and _joined_at(event.participant) < participant.joined_at
        )
        if not old:
            participant.left_at = _event_time(event)

        is_human = role in (ParticipantRole.CALLER, ParticipantRole.SUPPORT)
        new_mode = session.agent_mode
        if is_human and not old and session.agent_mode != AgentMode.WRAP_UP:
            await db.flush()
            new_mode = await _mode_for_people(db, session)
        if new_mode != session.agent_mode:
            old_mode = session.agent_mode
            session.agent_mode = new_mode
            session.metadata_version += 1
            db.add(
                AgentEvent(
                    session_id=session.id,
                    event_type="mode_changed",
                    actor="system",
                    payload={"old": old_mode.value, "new": new_mode.value},
                )
            )
            await db.commit()
            try:
                await dispatch.update_room_metadata(request.app.state.lkapi, session)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to update room metadata on participant left")
        else:
            await db.commit()

    await failures.participant_left(session.id, role, event.participant)


async def _handle_connection_aborted(request: Request, event) -> None:
    """A participant could not finish the connection to the room."""
    session = await _session_by_room(event.room.name)
    if session is None:
        return
    role = _role_for_identity(session, event.participant.identity)
    if role is not None:
        await failures.connection_aborted(session.id, role, event.participant)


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
        recording = await egress.apply_egress_info(db, session.id, info)
        await db.commit()
    if recording is not None:
        await failures.recording_failed(recording)
        if await _came_back(recording):
            _spawn(_resume_call(request.app.state.lkapi, session.id, session.room_name))


async def _came_back(recording: Recording) -> bool:
    """The recording of the person's old connection ended after the person came back. The
    events of the new connection found it still running, so they started none."""
    if (
        recording.kind != RecordingKind.PARTICIPANT
        or recording.role not in egress.HUMAN_ROLES
        or recording.state in egress.IN_PROGRESS_STATES
    ):
        return False
    async with AsyncSessionLocal() as db:
        person = await db.scalar(
            select(SessionParticipant).where(
                SessionParticipant.session_id == recording.session_id,
                SessionParticipant.role == recording.role,
                SessionParticipant.left_at.is_(None),
            )
        )
    began = recording.started_at or recording.created_at
    # Only then: a recording that fails at once must not start again and again.
    return person is not None and person.joined_at is not None and person.joined_at > began


async def _handle_room_finished(request: Request, event) -> None:
    room_name = event.room.name
    session = await _session_by_room(room_name)
    if session is None:
        return

    async with AsyncSessionLocal() as db:
        # The lock: a purge at the same moment must not be undone.
        session = await db.get(Session, session.id, with_for_update=True)
        if session is None or session.state == SessionState.PURGED:
            return

        session.ended_at = datetime.now(UTC)
        if session.state != SessionState.CONSENT_DECLINED:
            session.state = SessionState.COMPLETED
        await db.commit()

        try:
            await transcripts.export_transcript(db, request.app.state.gcs_client, session)
        except Exception:  # noqa: BLE001
            logger.exception("Transcript export failed for session %s", session.id)

    starts = [s.task for (sid, _), s in _starting.items() if sid == session.id and s.task]
    if starts:  # a call shorter than the start: its recording is not missing yet
        _spawn(_check_after(starts, session.id))
    else:
        await failures.check_finished_session(session.id)


async def _check_after(starts: list[asyncio.Task[None]], session_id: uuid.UUID) -> None:
    await asyncio.wait(starts)
    await failures.check_finished_session(session_id)
