"""Failure log API (#2616): the agent writes, support users read.

The admin page is static/support-web/failures/index.html.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import schemas
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..deps import SupportTokenPayload, require_service_key, require_support_user
from ..models import (
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionFeedback,
    SessionParticipant,
    TranscriptUtterance,
)
from ..services import failures, media_access, recorder, storage

router = APIRouter(prefix="/v1/sessions", tags=["failures"])
admin_router = APIRouter(prefix="/v1/admin/failures", tags=["failures"])
settings = get_settings()
logger = logging.getLogger(__name__)

MAX_TRANSCRIPT_ROWS = 2000


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"error": {"code": "not_found", "message": "Session not found", "details": {}}},
    )


@router.post("/{session_id}/failures", response_model=schemas.AgentFailureResponse)
async def report_failures(
    session_id: uuid.UUID,
    body: schemas.AgentFailureRequest,
    _: None = Depends(require_service_key),
) -> schemas.AgentFailureResponse:
    """Failures that the agent worker saw. Auth: service. Idempotent."""
    async with AsyncSessionLocal() as db:
        if await db.get(Session, session_id) is None:
            raise _not_found()
    accepted = 0
    for f in body.failures:
        when = f.occurred_at if f.occurred_at.tzinfo else f.occurred_at.replace(tzinfo=UTC)
        accepted += await failures.record(
            session_id,
            f.type,
            f"agent:{f.client_failure_id}",
            detail=f.detail,
            occurred_at=when,
            source="agent",
        )
    return schemas.AgentFailureResponse(accepted=accepted)


async def _summaries(
    db: AsyncSession, rows: Sequence[SessionFailure], also: Sequence[uuid.UUID] = ()
) -> list[schemas.FailedSession]:
    """One summary for each session in ``rows``, newest failure first, then the
    sessions in ``also`` that have no failure."""
    by_session: dict[uuid.UUID, list[SessionFailure]] = {}
    for row in rows:
        by_session.setdefault(row.session_id, []).append(row)
    for extra in also:
        by_session.setdefault(extra, [])
    ids = list(by_session)
    sessions = {
        s.id: s for s in (await db.execute(select(Session).where(Session.id.in_(ids)))).scalars()
    }
    roles: dict[uuid.UUID, set[ParticipantRole]] = {}
    for sid, role in (
        await db.execute(
            select(SessionParticipant.session_id, SessionParticipant.role).where(
                SessionParticipant.session_id.in_(ids)
            )
        )
    ).all():
        roles.setdefault(sid, set()).add(role)

    out = []
    for sid, items in by_session.items():
        s = sessions[sid]
        present = roles.get(sid, set())
        duration = None
        if s.started_at and s.ended_at:
            duration = max(0, int((s.ended_at - s.started_at).total_seconds() * 1000))
        out.append(
            schemas.FailedSession(
                session_id=sid,
                session_type=(
                    "human"
                    if ParticipantRole.SUPPORT in present
                    else "ai_only"
                    if ParticipantRole.CALLER in present
                    else "not_joined"
                ),
                created_at=s.created_at,
                started_at=s.started_at,
                ended_at=s.ended_at,
                duration_ms=duration,
                failure_count=len(items),
                counts=dict(Counter(i.failure_type for i in items)),
                last_failure_at=max((i.occurred_at for i in items), default=None),
                app_version=s.app_version,
                app_platform=s.app_platform,
            )
        )
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(out, key=lambda x: x.last_failure_at or oldest, reverse=True)


@admin_router.get("", response_model=schemas.FailedSessionPage)
async def list_failed_sessions(
    _support: Annotated[SupportTokenPayload, Depends(require_support_user)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    failure_type: Annotated[str | None, Query(pattern=schemas.FAILURE_CODE_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: datetime | None = None,
) -> schemas.FailedSessionPage:
    """Sessions with failures, newest first. ``before`` is ``next_before`` of
    the previous page."""
    last = func.max(SessionFailure.occurred_at)
    since = datetime.now(UTC) - timedelta(days=days)
    query = select(SessionFailure.session_id, last).group_by(SessionFailure.session_id)
    query = query.having(last >= since)
    if failure_type:
        query = query.having(func.bool_or(SessionFailure.failure_type == failure_type))
    if before is not None:
        query = query.having(last < (before if before.tzinfo else before.replace(tzinfo=UTC)))
    query = query.order_by(last.desc(), SessionFailure.session_id).limit(limit + 1)
    async with AsyncSessionLocal() as db:
        found = (await db.execute(query)).all()
        page = found[:limit]
        rows = (
            await db.execute(
                select(SessionFailure).where(SessionFailure.session_id.in_([i for i, _ in page]))
            )
        ).scalars()
        sessions = await _summaries(db, rows.all())
    return schemas.FailedSessionPage(
        sessions=sessions, next_before=page[-1][1] if len(found) > limit else None
    )


def _playback(
    occurred_at: datetime, recordings: Sequence[Recording]
) -> tuple[int | None, int | None]:
    """``(recording id, offset ms)`` of the best recording of that moment: the
    composite first, because it has both people and the agent."""
    order = {RecordingKind.ROOM_COMPOSITE: 0, RecordingKind.PARTICIPANT: 1}
    playable = [
        r for r in recordings if r.state == RecordingState.COMPLETE and r.gcs_uri and r.started_at
    ]
    playable.sort(
        key=lambda r: (order.get(r.kind, 2), 0 if r.role == ParticipantRole.CALLER else 1, r.id)
    )
    for rec in playable:
        assert rec.started_at is not None
        offset = int((occurred_at - rec.started_at).total_seconds() * 1000)
        # Failures at the end of the call are logged a moment after the file ends.
        if 0 <= offset <= (rec.duration_ms or 0) + 5000:
            return rec.id, min(offset, rec.duration_ms or 0)
    return None, None


@admin_router.get("/{session_id}", response_model=schemas.FailedSessionDetail)
async def failed_session(
    session_id: uuid.UUID,
    request: Request,
    support: Annotated[SupportTokenPayload, Depends(require_support_user)],
) -> schemas.FailedSessionDetail:
    """One session with failures or feedback: both, the recordings with signed
    URLs, and the transcript."""
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        rows = (
            await db.execute(
                select(SessionFailure)
                .where(SessionFailure.session_id == session_id)
                .order_by(SessionFailure.occurred_at, SessionFailure.id)
            )
        ).scalars().all()
        comments = (
            await db.execute(
                select(SessionFeedback)
                .where(SessionFeedback.session_id == session_id)
                .order_by(SessionFeedback.occurred_at, SessionFeedback.id)
            )
        ).scalars().all()
        if session is None or not (rows or comments):
            raise _not_found()
        summary = (await _summaries(db, rows, also=[session_id]))[0]
        recordings = (
            await db.execute(
                select(Recording).where(Recording.session_id == session_id).order_by(Recording.id)
            )
        ).scalars().all()
        utterances = (
            await db.execute(
                select(TranscriptUtterance)
                .where(TranscriptUtterance.session_id == session_id)
                .order_by(TranscriptUtterance.start_ms, TranscriptUtterance.id)
                .limit(MAX_TRANSCRIPT_ROWS)
            )
        ).scalars().all()

    items = []
    for row in rows:
        recording_id, offset = _playback(row.occurred_at, recordings)
        session_offset = None
        if session.started_at:
            session_offset = int((row.occurred_at - session.started_at).total_seconds() * 1000)
        items.append(
            schemas.FailureOut(
                type=row.failure_type,
                source=row.source,
                occurred_at=row.occurred_at,
                detail=schemas.FailureDetail.model_validate(row.detail),
                session_offset_ms=session_offset,
                recording_id=recording_id,
                recording_offset_ms=offset,
            )
        )

    feedback = []
    for c in comments:
        recording_id, offset = _playback(c.occurred_at, recordings)
        feedback.append(
            schemas.FeedbackOut(
                comment=c.comment,
                status=c.status,
                occurred_at=c.occurred_at,
                last_question=c.last_question,
                last_answer=c.last_answer,
                consent_text_version=c.consent_text_version,
                training_allowed=c.training_allowed,
                session_offset_ms=c.start_ms,
                recording_id=recording_id,
                recording_offset_ms=offset,
            )
        )

    def signed(rec: Recording) -> str | None:
        if rec.state != RecordingState.COMPLETE or not rec.gcs_uri:
            return None
        try:
            return storage.make_signed_url(request.app.state.gcs_client, rec.gcs_uri)
        except Exception:  # noqa: BLE001 -- show the failures without the file
            logger.exception("signed URL failed for recording %s", rec.id)
            return None

    await media_access.record(
        support.email, "failure_detail", f"session/{session_id}", len(recordings)
    )
    return schemas.FailedSessionDetail(
        session=summary,
        failures=items,
        feedback=feedback,
        recordings=[
            schemas.FailureRecording(
                id=r.id,
                kind=r.kind,
                role=r.role,
                state=r.state,
                started_at=r.started_at,
                duration_ms=r.duration_ms,
                mime_type=r.mime_type,
                download_url=signed(r),
                own=r.egress_id.startswith(recorder.EGRESS_ID_PREFIX),
            )
            for r in recordings
        ],
        transcript=[
            schemas.FailureUtterance(start_ms=u.start_ms, role=u.role, text=u.text)
            for u in utterances
        ],
    )
