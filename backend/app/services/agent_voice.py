"""The agent's own voice as a recording file (#2632).

The agent worker saves what it says (agent/agent/voice_tap.py) and sends one
file after the call. The file has the real pauses between the sentences, so
``started_at`` is enough to align it with the person files. It lies in the
session's folder, so the purge and the retention rule delete it too.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta

from google.cloud import storage as gcs
from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import (
    ConsentEvent,
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionState,
    TranscriptUtterance,
    UtteranceSource,
)
from ..schemas import FailureDetail
from . import failures, storage

logger = logging.getLogger(__name__)
settings = get_settings()

MIME_TYPE = "audio/mp4"
MISSING_KEY = f"{failures.RECORDING_MISSING}:agent_voice"


class Refused(Exception):
    """The file must not be stored, now or later."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


async def caller_agreed(db: AsyncSession, session_id: uuid.UUID) -> bool:
    """The caller's "yes" to the recording is stored."""
    return bool(
        await db.scalar(
            select(
                exists().where(
                    ConsentEvent.session_id == session_id, ConsentEvent.accepted.is_(True)
                )
            )
        )
    )


async def store(
    client: gcs.Client,
    session_id: uuid.UUID,
    recording_id: str,
    data: bytes,
    *,
    started_at: datetime,
    duration_ms: int,
) -> bool:
    """Store the file and its row. True if it is new; a repeat changes nothing."""
    egress_id = f"agent-voice:{recording_id}"
    async with AsyncSessionLocal() as db:
        # The purge takes the same lock. Without it, a file could arrive between
        # the delete of the files and the end of the purge.
        session = await db.get(Session, session_id, with_for_update=True)
        if session is None or session.state == SessionState.PURGED:
            raise Refused(410, "session_gone")
        if not session.recording_enabled or not await caller_agreed(db, session_id):
            raise Refused(409, "recording_not_allowed")
        created = not await db.scalar(select(exists().where(Recording.egress_id == egress_id)))
        if created:
            stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
            path = f"sessions/{session_id}/media/agent-voice-{stamp}-{recording_id}.m4a"
            blob = client.bucket(settings.gcs_bucket).blob(path)
            await asyncio.to_thread(blob.upload_from_string, data, content_type=MIME_TYPE)
            await db.execute(
                insert(Recording).values(
                    session_id=session_id,
                    egress_id=egress_id,
                    kind=RecordingKind.AGENT_VOICE,
                    role=ParticipantRole.AGENT,
                    state=RecordingState.COMPLETE,
                    gcs_uri=storage.gcs_uri(path),
                    mime_type=MIME_TYPE,
                    duration_ms=duration_ms,
                    size_bytes=len(data),
                    started_at=started_at,
                    ended_at=started_at + timedelta(milliseconds=duration_ms),
                )
            )
        await db.commit()
    # A late file makes these two untrue.
    await failures.clear(session_id, MISSING_KEY)
    await failures.clear(session_id, f"agent:{recording_id}:upload")
    return created


async def check_missing() -> None:
    """Log finished sessions where the agent spoke and no voice file came.

    ``agent_llm`` rows exist only for replies that the agent gave. Never raises.
    """
    try:
        now = datetime.now(UTC)
        voice = select(Recording.id).where(
            Recording.session_id == Session.id, Recording.kind == RecordingKind.AGENT_VOICE
        )
        spoke = select(TranscriptUtterance.id).where(
            TranscriptUtterance.session_id == Session.id,
            TranscriptUtterance.source == UtteranceSource.AGENT_LLM,
            TranscriptUtterance.ai_enabled.is_(True),
        )
        # A failure row already says why there is no file.
        logged = select(SessionFailure.id).where(
            SessionFailure.session_id == Session.id,
            SessionFailure.detail["kind"].astext == RecordingKind.AGENT_VOICE.value,
        )
        async with AsyncSessionLocal() as db:
            found = (
                await db.execute(
                    select(Session.id, Session.ended_at).where(
                        Session.state == SessionState.COMPLETED,
                        Session.recording_enabled.is_(True),
                        Session.ended_at > now - timedelta(days=1),
                        Session.ended_at
                        < now - timedelta(seconds=settings.agent_voice_grace_seconds),
                        spoke.exists(),
                        ~voice.exists(),
                        ~logged.exists(),
                    )
                )
            ).all()
        for session_id, ended_at in found:
            await failures.record(
                session_id,
                failures.RECORDING_MISSING,
                MISSING_KEY,
                detail=FailureDetail(
                    kind=RecordingKind.AGENT_VOICE.value, role=ParticipantRole.AGENT
                ),
                occurred_at=ended_at,
            )
    except Exception:  # noqa: BLE001 -- logging must never break the sweeper
        logger.exception("agent voice check failed")
