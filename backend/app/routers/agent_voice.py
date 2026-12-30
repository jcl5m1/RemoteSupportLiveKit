"""Upload of the agent's own voice (#2632). Only the agent worker calls this."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from .. import schemas
from ..config import get_settings
from ..deps import require_service_key
from ..services import agent_voice

router = APIRouter(prefix="/v1/sessions", tags=["agent"])
settings = get_settings()


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"error": {"code": code, "message": message, "details": {}}},
    )


def _internal_only(request: Request) -> None:
    """The worker talks to the backend directly. A request that came through
    the public proxy has X-Forwarded-For, and gets the answer of no route."""
    if "x-forwarded-for" in request.headers:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


@router.put(
    "/{session_id}/agent-voice/{recording_id}",
    response_model=schemas.AgentVoiceResponse,
    dependencies=[Depends(_internal_only), Depends(require_service_key)],
)
async def upload_agent_voice(
    session_id: uuid.UUID,
    recording_id: Annotated[str, Path(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")],  # ULID
    request: Request,
    started_at: datetime,
    duration_ms: Annotated[int, Query(ge=1, le=86_400_000)],
) -> schemas.AgentVoiceResponse:
    """The body is one MP4 (AAC) file. Auth: service. Idempotent.

    409, 410, 413 and 422 are final. The worker tries again after all others.
    """
    limit = settings.agent_voice_max_bytes
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise _error(413, "file_too_large", "The file is too large")
    if data[4:8] != b"ftyp":
        raise _error(422, "bad_file", "The body is not an MP4 file")
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    try:
        created = await agent_voice.store(
            request.app.state.gcs_client,
            session_id,
            recording_id,
            bytes(data),
            started_at=started_at.astimezone(UTC),
            duration_ms=duration_ms,
        )
    except agent_voice.Refused as exc:
        raise _error(exc.status_code, exc.code, "The file is not stored") from exc
    return schemas.AgentVoiceResponse(recording_id=recording_id, created=created)
