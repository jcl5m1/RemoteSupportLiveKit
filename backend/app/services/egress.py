"""Egress orchestration. Full rationale in docs/06-recording-transcripts.md.

At most three egresses per session:
    1-2  Participant Egress, one per human  -> one MP4 (H.264 + AAC) per person
    3    Room Composite                     -> one MP4 for human review (FR-5.2)

The LiveKit Cloud Build plan refuses concurrent egresses past a small limit
(429 resource_exhausted, observed 2-5). One Track Egress per track (four) plus
the composite hit it, so support sessions now use one Participant Egress per
person, the same pattern as open-call recording (services/call_recording.py).

A Participant Egress needs only the identity, not a track SID, so it starts as
soon as the participant joins (``participant_joined``). ``track_published``
calls the same idempotent start again as a fallback.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from livekit import api
from sqlalchemy import exists, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import metrics
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import ParticipantRole, Recording, RecordingKind, RecordingState, Session
from . import consent, failures

logger = logging.getLogger(__name__)
settings = get_settings()

HUMAN_ROLES = (ParticipantRole.CALLER, ParticipantRole.SUPPORT)

# A participant egress row in one of these states blocks a second start for
# the same person. ENDING/terminal rows do not: a participant who left and
# rejoined gets a new egress (LiveKit ends the old one when they leave).
_LIVE_STATES = (RecordingState.STARTING, RecordingState.ACTIVE)


# Starts that got no clear answer (a timeout, a lost connection, an error of our
# database): LiveKit can have accepted them. The next try asks LiveKit first, else the
# person gets two recordings.
_unsure: set[tuple[uuid.UUID, ParticipantRole | None]] = set()


async def _lock_start(
    db: AsyncSession, session_id: uuid.UUID, role: ParticipantRole | None
) -> None:
    """One start at a time for each person, and for the composite (``role`` None).
    The end of the transaction releases it."""
    key = f"composite-egress:{session_id}"
    if role is not None:
        key = f"participant-egress:{session_id}:{role.value}"
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key}
    )


async def lock_all_starts(db: AsyncSession, session_id: uuid.UUID) -> None:
    """Wait for the starts that run, and let no new one begin (the purge). Call it before
    a lock on the session row: a start needs that row for its own one."""
    for role in (*HUMAN_ROLES, None):
        await _lock_start(db, session_id, role)


async def _may_record(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """Read it again behind the lock: the call can have ended, or its data are purged."""
    session = await db.get(Session, session_id)
    return session is not None and session.recording_enabled and session.ended_at is None


async def adopt_running(
    lkapi: api.LiveKitAPI, db: AsyncSession, session_id: uuid.UUID, room_name: str
) -> None:
    """Make the rows of the egresses that run in LiveKit. The caller commits."""
    running = await lkapi.egress.list_egress(
        api.ListEgressRequest(room_name=room_name, active=True)
    )
    for info in running.items:
        try:
            async with db.begin_nested():
                await apply_egress_info(db, session_id, info)
        except IntegrityError:  # a webhook made the same row at this moment
            pass


def participant_path(
    session_id: uuid.UUID, role: ParticipantRole, now: datetime | None = None
) -> str:
    """``sessions/<id>/media/<role>-participant-<utc>.mp4``. The role prefix
    lets ``apply_egress_info`` label rows from the requested path; the
    timestamp keeps a rejoin from overwriting the first file."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return f"sessions/{session_id}/media/{role.value}-participant-{stamp}.mp4"


def composite_path(session_id: uuid.UUID) -> str:
    return f"sessions/{session_id}/media/composite.mp4"


async def start_participant_egress(
    lkapi: api.LiveKitAPI,
    session: Session,
    role: ParticipantRole,
    identity: str,
) -> Recording | None:
    """Start one Participant Egress for a human and insert its ``recordings`` row.

    Idempotent: at most one live participant egress per (session, role).
    ``participant_joined`` and every ``track_published`` call this, LiveKit
    retries webhooks, and the 429 retry calls it too. A transaction-scoped
    advisory lock serializes concurrent calls for the same person, so two
    webhooks that arrive together cannot both start an egress.

    Skips: the agent, unknown identities, sessions with
    ``recording_enabled=False``, and a person without a stored "yes" to the
    consent text.
    """
    if role not in HUMAN_ROLES or not session.recording_enabled:
        return None

    key = (session.id, role)
    async with AsyncSessionLocal() as db:
        await _lock_start(db, session.id, role)
        if not await _may_record(db, session.id):
            return None
        if key in _unsure:
            await adopt_running(lkapi, db, session.id, session.room_name)
        existing_result = await db.execute(
            select(Recording)
            .where(
                Recording.session_id == session.id,
                Recording.kind == RecordingKind.PARTICIPANT,
                Recording.role == role,
                Recording.state.in_(_LIVE_STATES),
            )
            .limit(1)
        )
        existing: Recording | None = existing_result.scalar_one_or_none()
        version = await consent.session_version(db, session.id, role.value)
        if existing is not None:
            await _found(db, existing, key, version)
            return existing
        if version is None:
            logger.warning("no consent stored for %s/%s: not recorded", role.value, session.id)
            return None

        egress_request = api.ParticipantEgressRequest(
            room_name=session.room_name,
            identity=identity,
            screen_share=False,
            file_outputs=[
                api.EncodedFileOutput(
                    file_type=api.EncodedFileType.MP4,
                    filepath=participant_path(session.id, role),
                    gcp=api.GCPUpload(
                        credentials=settings.gcp_credentials_json,
                        bucket=settings.gcs_bucket,
                    ),
                )
            ],
        )
        info = await _asked(key, lkapi.egress.start_participant_egress(egress_request))

        # Commits, which also releases the advisory lock.
        recording = await _upsert_recording(
            db,
            session_id=session.id,
            egress_id=info.egress_id,
            kind=RecordingKind.PARTICIPANT,
            role=role,
            track_sid=None,
            consent_text_version=version,
        )
    # A later start succeeded, so an earlier refusal is not a failure.
    _unsure.discard(key)
    await failures.clear(session.id, failures.refused_key(RecordingKind.PARTICIPANT, role))
    return recording


async def start_room_composite_egress(
    lkapi: api.LiveKitAPI,
    session: Session,
) -> Recording | None:
    """Start the room composite egress once both humans have published.

    The file holds everyone, so everyone who belongs to the session must have
    a stored "yes" to the consent text. The lock is as in ``start_participant_egress``:
    the starts of the two people run at the same time.
    """
    key = (session.id, None)
    async with AsyncSessionLocal() as db:
        await _lock_start(db, session.id, None)
        if not await _may_record(db, session.id):
            return None
        if key in _unsure:
            await adopt_running(lkapi, db, session.id, session.room_name)
        existing_result = await db.execute(
            select(Recording)
            .where(
                Recording.session_id == session.id,
                Recording.kind == RecordingKind.ROOM_COMPOSITE,
            )
            .limit(1)
        )
        existing: Recording | None = existing_result.scalar_one_or_none()
        roles = [ParticipantRole.CALLER]
        if session.support_identity:
            roles.append(ParticipantRole.SUPPORT)
        versions = [await consent.session_version(db, session.id, r.value) for r in roles]
        accepted = [v for v in versions if v is not None]
        everyone = len(accepted) == len(roles)
        # The weakest answer counts for the shared file.
        version = (
            min(accepted, key=lambda v: v in consent.TRAINING_CONSENT_VERSIONS)
            if everyone
            else None
        )
        if existing is not None:
            await _found(db, existing, key, version)
            return existing
        if version is None:
            logger.warning("no consent from everyone in %s: no composite", session.id)
            return None

        egress_request = api.RoomCompositeEgressRequest(
            room_name=session.room_name,
            layout="grid",
            audio_only=False,
            file_outputs=[
                api.EncodedFileOutput(
                    file_type=api.EncodedFileType.MP4,
                    filepath=composite_path(session.id),
                    gcp=api.GCPUpload(
                        credentials=settings.gcp_credentials_json,
                        bucket=settings.gcs_bucket,
                    ),
                )
            ],
        )
        info = await _asked(key, lkapi.egress.start_room_composite_egress(egress_request))

        recording = await _upsert_recording(
            db,
            session_id=session.id,
            egress_id=info.egress_id,
            kind=RecordingKind.ROOM_COMPOSITE,
            role=None,
            track_sid=None,
            consent_text_version=version,
        )
    _unsure.discard(key)
    await failures.clear(session.id, failures.refused_key(RecordingKind.ROOM_COMPOSITE, None))
    return recording


async def _asked(
    key: tuple[uuid.UUID, ParticipantRole | None], start: Awaitable[api.EgressInfo]
) -> api.EgressInfo:
    """The answer of LiveKit. ``key`` stays unsure until our row is there."""
    _unsure.add(key)
    try:
        return await start
    except Exception as exc:
        if is_concurrency_limit(exc):
            _unsure.discard(key)  # a clear "no"
        raise


async def _found(
    db: AsyncSession,
    recording: Recording,
    key: tuple[uuid.UUID, ParticipantRole | None],
    version: str | None,
) -> None:
    """The recording runs already. A row from a webhook or from ``adopt_running`` has no
    consent version yet, and an earlier try can have logged a refusal."""
    if recording.consent_text_version is None:
        recording.consent_text_version = version
    await db.commit()
    _unsure.discard(key)
    await failures.clear(recording.session_id, failures.refused_key(recording.kind, key[1]))


async def _upsert_recording(
    db: AsyncSession,
    *,
    session_id: uuid.UUID,
    egress_id: str,
    kind: RecordingKind,
    role: ParticipantRole | None,
    track_sid: str | None,
    consent_text_version: str | None,
) -> Recording:
    """Insert the ``recordings`` row for a just-started egress, or fill in the
    row that an early egress webhook already created.

    The ``egress_started`` webhook can arrive and commit its row at any moment
    after LiveKit accepts the start, even between a SELECT and our INSERT. A
    plain insert then fails on ``recordings_egress_id_key`` and the row never
    gets its role. ON CONFLICT closes that window atomically. The state is not
    overwritten: the webhook state is newer than "starting".
    """
    stmt = pg_insert(Recording).values(
        session_id=session_id,
        egress_id=egress_id,
        kind=kind,
        role=role,
        track_sid=track_sid,
        state=RecordingState.STARTING,
        consent_text_version=consent_text_version,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Recording.egress_id],
        set_={
            "kind": kind,
            "role": role,
            "track_sid": track_sid,
            "consent_text_version": consent_text_version,
        },
    )
    await db.execute(stmt)
    await db.commit()
    result = await db.execute(
        select(Recording)
        .where(Recording.egress_id == egress_id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


_EGRESS_STATUS_MAP = {
    api.EgressStatus.EGRESS_STARTING: RecordingState.STARTING,
    api.EgressStatus.EGRESS_ACTIVE: RecordingState.ACTIVE,
    api.EgressStatus.EGRESS_ENDING: RecordingState.ENDING,
    api.EgressStatus.EGRESS_COMPLETE: RecordingState.COMPLETE,
    api.EgressStatus.EGRESS_FAILED: RecordingState.FAILED,
    api.EgressStatus.EGRESS_ABORTED: RecordingState.ABORTED,
    api.EgressStatus.EGRESS_LIMIT_REACHED: RecordingState.FAILED,
}

IN_PROGRESS_STATES = (RecordingState.STARTING, RecordingState.ACTIVE, RecordingState.ENDING)

# Backoff for retrying an egress start after LiveKit's concurrent-egress limit
# (429 resource_exhausted). The triggering webhooks fire once, so without a
# retry a rejected start loses that recording for good. Back-to-back calls (the
# weekly E2E suite) overlap in time, so the horizon is minutes. A retry stops
# by itself when the room is gone (LiveKit then refuses with a non-429 error).
START_RETRY_DELAYS = (5.0, 15.0, 45.0, 90.0)


def is_concurrency_limit(exc: BaseException) -> bool:
    return (
        isinstance(exc, api.ServerError)
        and exc.code == api.ServerErrorCode.RESOURCE_EXHAUSTED
    )


async def _retry_on_egress_limit(
    label: str,
    start: Callable[[], Awaitable[None]],
    refused: Callable[[BaseException], Awaitable[None]],
) -> None:
    last: BaseException | None = None
    for attempt, delay in enumerate(START_RETRY_DELAYS, start=1):
        await asyncio.sleep(delay)
        try:
            await start()
            logger.info("%s started after %d retry attempt(s)", label, attempt)
            return
        except Exception as exc:  # noqa: BLE001
            if not is_concurrency_limit(exc):
                logger.exception("%s retry gave up", label)
                # The limit is the cause when the room ended during the retry.
                await refused(last or exc)
                return
            last = exc
            logger.warning(
                "%s still over the concurrency limit (attempt %d/%d)",
                label,
                attempt,
                len(START_RETRY_DELAYS),
            )
    logger.error("%s retries exhausted; recording lost", label)
    if last is not None:
        await refused(last)


async def start_participant_egress_with_retry(
    lkapi: api.LiveKitAPI,
    session_id: uuid.UUID,
    role: ParticipantRole,
    identity: str,
) -> None:
    """Background retry for start_participant_egress after the concurrency limit."""

    async def start() -> None:
        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
            if session is None or not session.recording_enabled:
                return
            await start_participant_egress(lkapi, session, role, identity)

    async def refused(exc: BaseException) -> None:
        await failures.recording_refused(session_id, RecordingKind.PARTICIPANT, role, exc)

    await _retry_on_egress_limit(
        f"participant egress {role.value}/{session_id}", start, refused
    )


async def start_room_composite_egress_with_retry(
    lkapi: api.LiveKitAPI, session_id: uuid.UUID
) -> None:
    """Background retry for start_room_composite_egress after the concurrency limit."""

    async def start() -> None:
        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
            if session is None or not session.recording_enabled:
                return
            await start_room_composite_egress(lkapi, session)

    async def refused(exc: BaseException) -> None:
        await failures.recording_refused(session_id, RecordingKind.ROOM_COMPOSITE, None, exc)

    await _retry_on_egress_limit(f"room composite for session {session_id}", start, refused)


def ts_to_datetime(value: int) -> datetime:
    """LiveKit timestamp -> datetime. Rooms and participants use Unix seconds,
    ``EgressInfo`` uses nanoseconds; milliseconds and microseconds are tolerated."""
    unit = 1
    while value // unit > 100_000_000_000:  # too large for seconds: scale down a unit
        unit *= 1000
    # Integer arithmetic: a float cannot hold nanoseconds since 1970.
    seconds, rest = divmod(value, unit)
    return datetime.fromtimestamp(seconds, tz=UTC) + timedelta(
        microseconds=rest * 1_000_000 // unit
    )


def _mime_type_for_filename(filename: str) -> str | None:
    if filename.endswith(".mp4"):
        return "video/mp4"
    if filename.endswith(".ogg"):
        return "audio/ogg"
    if filename.endswith(".ivf"):
        return "video/x-ivf"
    return None


def _role_from_filename(filename: str) -> ParticipantRole | None:
    name = filename.split("/")[-1]
    if name.startswith("caller-"):
        return ParticipantRole.CALLER
    if name.startswith("support-"):
        return ParticipantRole.SUPPORT
    if name.startswith("agent-"):
        return ParticipantRole.AGENT
    return None


def _kind_from_filename(filename: str) -> RecordingKind | None:
    if "-participant-" in filename:
        return RecordingKind.PARTICIPANT
    if "-video-" in filename:
        return RecordingKind.TRACK_VIDEO
    if "-audio-" in filename:
        return RecordingKind.TRACK_AUDIO
    if "composite" in filename:
        return RecordingKind.ROOM_COMPOSITE
    return None


def _requested_filepath(info: api.EgressInfo) -> str:
    """The file path asked for in the start request. ``file_results`` is empty
    until the egress writes a file, so ``egress_started`` only has this."""
    if info.HasField("track") and info.track.HasField("file"):
        return info.track.file.filepath
    if info.HasField("participant"):
        p_outputs = info.participant.file_outputs
        return p_outputs[0].filepath if p_outputs else ""
    if info.HasField("room_composite"):
        outputs = info.room_composite.file_outputs
        if outputs:
            return outputs[0].filepath
        if info.room_composite.HasField("file"):
            return info.room_composite.file.filepath
    return ""


async def apply_egress_info(
    db: AsyncSession, session_id: uuid.UUID, info: api.EgressInfo
) -> Recording | None:
    """Mirror one ``EgressInfo`` (from a webhook or ``list_egress``) into its
    ``recordings`` row, creating the row if the egress is unknown. The caller
    commits. Returns None for egress types we don't record."""
    result = await db.execute(select(Recording).where(Recording.egress_id == info.egress_id))
    recording: Recording | None = result.scalar_one_or_none()

    filename = info.file_results[0].filename if info.file_results else _requested_filepath(info)
    if info.HasField("track"):
        kind = _kind_from_filename(filename) or RecordingKind.TRACK_AUDIO
        role = _role_from_filename(filename)
        track_sid: str | None = info.track.track_id
    elif info.HasField("participant"):
        kind, track_sid = RecordingKind.PARTICIPANT, None
        role = _role_from_filename(filename)
    elif info.HasField("room_composite"):
        kind, role, track_sid = RecordingKind.ROOM_COMPOSITE, None, None
    else:
        return recording

    state = _EGRESS_STATUS_MAP.get(info.status, RecordingState.STARTING)
    if recording is None:
        recording = Recording(
            session_id=session_id,
            egress_id=info.egress_id,
            kind=kind,
            role=role,
            track_sid=track_sid,
            state=state,
        )
        db.add(recording)
    elif recording.role is None and role is not None:
        # Row created from an early event, before the filename was known.
        recording.kind, recording.role = kind, role

    recording.state = state
    metrics.EGRESS_EVENTS.labels(kind=recording.kind.value, state=recording.state.value).inc()
    if info.started_at:
        recording.started_at = ts_to_datetime(info.started_at)
    if info.ended_at:
        recording.ended_at = ts_to_datetime(info.ended_at)
    if info.error:
        recording.error = info.error

    if state not in IN_PROGRESS_STATES and info.file_results:
        file_result = info.file_results[0]
        if file_result.started_at:
            # The file starts a moment (about 0.2-0.4 s) after the egress. The
            # failures page seeks in the file, so the file time is the right one.
            recording.started_at = ts_to_datetime(file_result.started_at)
        recording.gcs_uri = f"gs://{settings.gcs_bucket}/{file_result.filename}"
        recording.size_bytes = file_result.size if file_result.size else None
        # FileInfo durations are nanoseconds, like the other EgressInfo fields.
        recording.duration_ms = (
            int(file_result.duration // 1_000_000) if file_result.duration else None
        )
        recording.mime_type = _mime_type_for_filename(file_result.filename)
    return recording


# LiveKit forgets ended egresses after a while, so list_egress eventually 404s.
# A row that stayed in progress past this grace is dead: mark it failed instead
# of polling forever.
LOST_EGRESS_GRACE = timedelta(minutes=10)


async def is_recording(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """A recording runs, or LiveKit still saves its file."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    Recording.session_id == session_id, Recording.state.in_(IN_PROGRESS_STATES)
                )
            )
        )
    )


async def reconcile_recordings(lkapi: api.LiveKitAPI, session_id: uuid.UUID | None = None) -> int:
    """Poll LiveKit for recordings still marked in progress and catch them up.

    Webhooks are the fast path; this covers events that were lost or failed, so
    a finished recording can't stay "starting" forever. Called when recordings
    are listed and from the periodic sweeper. Returns the number of rows whose
    state changed.
    """
    changed = 0
    failed: list[Recording] = []
    async with AsyncSessionLocal() as db:
        query = select(Recording).where(Recording.state.in_(IN_PROGRESS_STATES))
        if session_id is not None:
            query = query.where(Recording.session_id == session_id)
        for rec in (await db.execute(query)).scalars().all():
            try:
                resp = await lkapi.egress.list_egress(
                    api.ListEgressRequest(egress_id=rec.egress_id)
                )
            except api.ServerError as exc:
                if (
                    exc.code == api.ServerErrorCode.NOT_FOUND
                    and rec.created_at is not None
                    and rec.created_at < datetime.now(UTC) - LOST_EGRESS_GRACE
                ):
                    rec.state = RecordingState.FAILED
                    rec.error = "egress no longer known to LiveKit"
                    changed += 1
                    failed.append(rec)
                else:
                    logger.warning("list_egress failed for %s: %s", rec.egress_id, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("list_egress failed for %s: %s", rec.egress_id, exc)
                continue
            for info in resp.items:
                if info.egress_id == rec.egress_id:
                    before = rec.state
                    await apply_egress_info(db, rec.session_id, info)
                    changed += rec.state != before
                    if rec.state in failures.FAILED_RECORDING_STATES:
                        failed.append(rec)
        await db.commit()
    for rec in failed:
        await failures.recording_failed(rec)
    if changed:
        logger.info("reconciled %d recording(s) from LiveKit egress status", changed)
    return changed
