"""Egress orchestration. Full rationale in docs/06-recording-transcripts.md.

Five egresses per session:
    1-4  Track Egress, one per human track  -> the four separate files (FR-5.1)
    5    Room Composite                     -> one MP4 for human review (FR-5.2)

Track egress is started from the ``track_published`` webhook, because a track
SID does not exist until the track is published and ``TrackEgressRequest``
requires one. There is no way to pre-arm this at room creation.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from livekit import api
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import metrics
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import ParticipantRole, Recording, RecordingKind, RecordingState

if TYPE_CHECKING:
    from ..models import Session

VIDEO_EXT = "mp4"  # H.264 is forced client-side; see docs/06 ADR
AUDIO_EXT = "ogg"  # Opus

logger = logging.getLogger(__name__)
settings = get_settings()


def media_path(session_id: uuid.UUID, role: ParticipantRole, media: str, track_sid: str) -> str:
    ext = VIDEO_EXT if media == "video" else AUDIO_EXT
    return f"sessions/{session_id}/media/{role.value}-{media}-{track_sid}.{ext}"


def composite_path(session_id: uuid.UUID) -> str:
    return f"sessions/{session_id}/media/composite.mp4"


async def start_track_egress(
    lkapi: api.LiveKitAPI,
    session: Session,
    role: ParticipantRole,
    track_sid: str,
    is_video: bool,
) -> Recording | None:
    """Start one Track Egress and insert a ``recordings`` row.

    Idempotent: key on (session_id, track_sid). LiveKit retries webhooks, and a
    duplicate ``track_published`` must not start a second egress.

    Skips: the agent's own audio track, and any session with
    ``recording_enabled=False``.
    """
    if role == ParticipantRole.AGENT or not session.recording_enabled:
        return None

    media = "video" if is_video else "audio"
    kind = RecordingKind.TRACK_VIDEO if is_video else RecordingKind.TRACK_AUDIO
    filepath = media_path(session.id, role, media, track_sid)

    async with AsyncSessionLocal() as db:
        existing_result = await db.execute(
            select(Recording).where(
                Recording.session_id == session.id,
                Recording.track_sid == track_sid,
            )
        )
        existing: Recording | None = existing_result.scalar_one_or_none()
        if existing is not None:
            return existing

        info = await lkapi.egress.start_track_egress(
            api.TrackEgressRequest(
                room_name=session.room_name,
                track_id=track_sid,
                file=api.DirectFileOutput(
                    filepath=filepath,
                    gcp=api.GCPUpload(
                        credentials=settings.gcp_credentials_json,
                        bucket=settings.gcs_bucket,
                    ),
                ),
            )
        )

        # An egress webhook can arrive (and create the row) before this returns.
        early = await db.execute(select(Recording).where(Recording.egress_id == info.egress_id))
        recording = early.scalar_one_or_none()
        if recording is None:
            recording = Recording(
                session_id=session.id,
                egress_id=info.egress_id,
                kind=kind,
                role=role,
                track_sid=track_sid,
                state=RecordingState.STARTING,
            )
            db.add(recording)
        else:
            recording.kind, recording.role, recording.track_sid = kind, role, track_sid
        await db.commit()
        return recording


async def start_room_composite_egress(
    lkapi: api.LiveKitAPI,
    session: Session,
) -> Recording | None:
    """Start the room composite egress once both humans have published."""
    async with AsyncSessionLocal() as db:
        existing_result = await db.execute(
            select(Recording).where(
                Recording.session_id == session.id,
                Recording.kind == RecordingKind.ROOM_COMPOSITE,
            )
        )
        existing: Recording | None = existing_result.scalar_one_or_none()
        if existing is not None:
            return existing

        info = await lkapi.egress.start_room_composite_egress(
            api.RoomCompositeEgressRequest(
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
        )

        recording = Recording(
            session_id=session.id,
            egress_id=info.egress_id,
            kind=RecordingKind.ROOM_COMPOSITE,
            role=None,
            track_sid=None,
            state=RecordingState.STARTING,
        )
        db.add(recording)
        await db.commit()
        return recording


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


def ts_to_datetime(value: int) -> datetime:
    """LiveKit timestamp -> datetime. Rooms and participants use Unix seconds,
    ``EgressInfo`` uses nanoseconds; milliseconds and microseconds are tolerated."""
    while value > 100_000_000_000:  # too large for seconds: scale down a unit
        value //= 1000
    return datetime.fromtimestamp(value, tz=UTC)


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
    if "-video-" in filename:
        return RecordingKind.TRACK_VIDEO
    if "-audio-" in filename:
        return RecordingKind.TRACK_AUDIO
    if "composite" in filename:
        return RecordingKind.ROOM_COMPOSITE
    return None


async def apply_egress_info(
    db: AsyncSession, session_id: uuid.UUID, info: api.EgressInfo
) -> Recording | None:
    """Mirror one ``EgressInfo`` (from a webhook or ``list_egress``) into its
    ``recordings`` row, creating the row if the egress is unknown. The caller
    commits. Returns None for egress types we don't record."""
    result = await db.execute(select(Recording).where(Recording.egress_id == info.egress_id))
    recording: Recording | None = result.scalar_one_or_none()

    filename = info.file_results[0].filename if info.file_results else ""
    if info.HasField("track"):
        kind = _kind_from_filename(filename) or RecordingKind.TRACK_AUDIO
        role = _role_from_filename(filename)
        track_sid: str | None = info.track.track_id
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
        recording.gcs_uri = f"gs://{settings.gcs_bucket}/{file_result.filename}"
        recording.size_bytes = file_result.size if file_result.size else None
        recording.duration_ms = int(file_result.duration * 1000) if file_result.duration else None
        recording.mime_type = _mime_type_for_filename(file_result.filename)
    return recording


async def reconcile_recordings(lkapi: api.LiveKitAPI, session_id: uuid.UUID | None = None) -> int:
    """Poll LiveKit for recordings still marked in progress and catch them up.

    Webhooks are the fast path; this covers events that were lost or failed, so
    a finished recording can't stay "starting" forever. Called when recordings
    are listed and from the periodic sweeper. Returns the number of rows whose
    state changed.
    """
    changed = 0
    async with AsyncSessionLocal() as db:
        query = select(Recording).where(Recording.state.in_(IN_PROGRESS_STATES))
        if session_id is not None:
            query = query.where(Recording.session_id == session_id)
        for rec in (await db.execute(query)).scalars().all():
            try:
                resp = await lkapi.egress.list_egress(
                    api.ListEgressRequest(egress_id=rec.egress_id)
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("list_egress failed for %s: %s", rec.egress_id, exc)
                continue
            for info in resp.items:
                if info.egress_id == rec.egress_id:
                    before = rec.state
                    await apply_egress_info(db, rec.session_id, info)
                    changed += rec.state != before
        await db.commit()
    if changed:
        logger.info("reconciled %d recording(s) from LiveKit egress status", changed)
    return changed
