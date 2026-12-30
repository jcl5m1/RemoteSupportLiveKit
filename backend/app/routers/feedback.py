"""Spoken feedback of callers (#2617): the agent worker writes, support reads.

One session with its feedback: GET /v1/admin/failures/{session_id}. The
page is static/support-web/failures/index.html.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import schemas
from ..db import AsyncSessionLocal
from ..deps import SupportTokenPayload, require_service_key, require_support_user
from ..models import ConsentEvent, Session, SessionFeedback, SessionState
from ..services import media_access

router = APIRouter(prefix="/v1/sessions", tags=["feedback"])
admin_router = APIRouter(prefix="/v1/admin/feedback", tags=["feedback"])

# Consent texts that name development and training. Text v1.0 does not (#2619).
TRAINING_CONSENT_VERSIONS = frozenset({"v2.0"})

FeedbackId = Annotated[str, Path(pattern=r"^[0-9A-Za-z-]{8,64}$")]


async def _consent(db: AsyncSession, session_id: uuid.UUID) -> tuple[str | None, bool]:
    """``(oldest accepted text version, use for training allowed)``.

    Every answer in the session counts, not only the newest: a supporter who
    accepts the new text later must not open the words of a caller who saw the
    old one.
    """
    answers = (
        await db.execute(
            select(ConsentEvent.accepted, ConsentEvent.consent_text_version)
            .where(ConsentEvent.session_id == session_id)
            .order_by(ConsentEvent.id)
        )
    ).all()
    if not answers or not all(a.accepted for a in answers):
        return None, False
    versions = [a.consent_text_version for a in answers]
    old = next((v for v in versions if v not in TRAINING_CONSENT_VERSIONS), None)
    return old or versions[0], old is None


@router.put("/{session_id}/feedback/{client_feedback_id}", response_model=schemas.FeedbackSaved)
async def save_feedback(
    session_id: uuid.UUID,
    client_feedback_id: FeedbackId,
    body: schemas.FeedbackIn,
    _: None = Depends(require_service_key),
) -> schemas.FeedbackSaved:
    """Create or replace one feedback. Auth: service. Idempotent."""
    async with AsyncSessionLocal() as db:
        session = await db.get(Session, session_id)
        # A late retry must not bring back the words of a purged session.
        if session is None or session.state == SessionState.PURGED:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "error": {"code": "not_found", "message": "Session not found", "details": {}}
                },
            )
        version, training = await _consent(db, session_id)
        values = body.model_dump()
        if body.agent_mode is not None:
            values["agent_mode"] = body.agent_mode.value
        result = await db.execute(
            insert(SessionFeedback)
            .values(
                session_id=session_id,
                client_feedback_id=client_feedback_id,
                consent_text_version=version,
                training_allowed=training,
                **values,
            )
            .on_conflict_do_update(
                index_elements=["session_id", "client_feedback_id"],
                # Not the consent: the words keep the text they were said under.
                set_={k: values[k] for k in ("comment", "status", "end_ms")},
            )
            .returning(SessionFeedback.training_allowed)
        )
        training = result.scalar_one()
        await db.commit()
    return schemas.FeedbackSaved(client_feedback_id=client_feedback_id, training_allowed=training)


@router.delete(
    "/{session_id}/feedback/{client_feedback_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def delete_feedback(
    session_id: uuid.UUID,
    client_feedback_id: FeedbackId,
    _: None = Depends(require_service_key),
) -> None:
    """The caller took the feedback back in the call. Auth: service. Idempotent."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            delete(SessionFeedback).where(
                SessionFeedback.session_id == session_id,
                SessionFeedback.client_feedback_id == client_feedback_id,
            )
        )
        await db.commit()


@admin_router.get("", response_model=schemas.FeedbackPage)
async def list_feedback(
    support: Annotated[SupportTokenPayload, Depends(require_support_user)],
    days: Annotated[int, Query(ge=1, le=365)] = 30,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: datetime | None = None,
) -> schemas.FeedbackPage:
    """All comments, newest first. ``before`` is ``next_before`` of the previous
    page."""
    query = (
        select(SessionFeedback, Session.app_version, Session.app_platform)
        .join(Session, Session.id == SessionFeedback.session_id)
        .where(SessionFeedback.occurred_at >= datetime.now(UTC) - timedelta(days=days))
        .order_by(SessionFeedback.occurred_at.desc(), SessionFeedback.id.desc())
        .limit(limit + 1)
    )
    if before is not None:
        before = before if before.tzinfo else before.replace(tzinfo=UTC)
        query = query.where(SessionFeedback.occurred_at < before)
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(query)).all()
    # The list has the words of callers, as a transcript (#2628).
    for session_id, items in Counter(f.session_id for f, _, _ in rows[:limit]).items():
        await media_access.record(support.email, "feedback", f"session/{session_id}", items)
    return schemas.FeedbackPage(
        feedback=[
            schemas.FeedbackListItem(
                session_id=f.session_id,
                occurred_at=f.occurred_at,
                comment=f.comment,
                status=f.status,
                app_version=version,
                app_platform=platform,
                training_allowed=f.training_allowed,
            )
            for f, version, platform in rows[:limit]
        ],
        next_before=rows[limit - 1][0].occurred_at if len(rows) > limit else None,
    )
