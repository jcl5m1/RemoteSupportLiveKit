"""Routes of our own call recorder (#2635). Only the recorder calls them."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request

from .. import schemas
from ..deps import require_service_key
from ..models import ParticipantRole
from ..services import recorder
from .agent_voice import _error, _internal_only

router = APIRouter(
    prefix="/v1/recorder",
    tags=["recorder"],
    dependencies=[Depends(_internal_only), Depends(require_service_key)],
)


@router.post("/sync", response_model=schemas.RecorderSyncResponse)
async def sync(
    body: schemas.RecorderSyncRequest, request: Request
) -> schemas.RecorderSyncResponse:
    """The recorder says what it records, and gets the people to record."""
    return await recorder.sync(request.app.state.lkapi, body)


@router.put("/sessions/{session_id}/files/{file_id}", response_model=schemas.RecorderFileResponse)
async def upload_file(
    session_id: uuid.UUID,
    file_id: Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")],
    request: Request,
    role: Literal["caller", "support"],
    started_at: datetime,
    duration_ms: Annotated[int, Query(ge=1, le=86_400_000)],
) -> schemas.RecorderFileResponse:
    """The body is one MP4 or WebM file. Idempotent.

    409, 410, 413 and 422 are final: the recorder deletes its copy. It tries
    again after all others.
    """
    mime_type = request.headers.get("content-type", "")
    if mime_type not in recorder.EXTENSIONS:
        raise _error(422, "bad_file", "The content type is not allowed")
    try:
        created = await recorder.store_file(
            request.app.state.gcs_client,
            session_id,
            file_id,
            request.stream(),
            role=ParticipantRole(role),
            mime_type=mime_type,
            started_at=recorder.started_utc(started_at),
            duration_ms=duration_ms,
        )
    except recorder.Refused as exc:
        raise _error(exc.status_code, exc.code, "The file is not stored") from exc
    return schemas.RecorderFileResponse(file_id=file_id, created=created)
