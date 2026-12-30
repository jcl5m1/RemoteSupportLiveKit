"""Failure log of support sessions (#2616).

Every failure is one ``session_failures`` row. Rules:

* **Logging never breaks a call.** The public functions catch and log all
  errors.
* **Writes are idempotent.** LiveKit retries webhooks and the agent retries its
  POST, so each failure has a ``dedupe_key`` that is unique in its session.
* **No private content.** ``detail`` is a ``schemas.FailureDetail``: codes and
  numbers. Error messages are not stored, because a provider can put the
  caller's words in them.

| Type | Written by | When |
|---|---|---|
| recording_refused | backend | LiveKit refused to start an egress, also after the retries |
| recording_failed | backend | an egress started and then failed or was aborted |
| recording_missing | backend | the session ended and an expected recording has no row |
| recorder_failed | backend | our own recorder did not record a person (services/recorder.py) |
| dropped_connection | backend | a person left without a hang-up |
| unclean_end | backend | the sweeper closed the session, or the caller never joined |
| agent_missing | backend | the session ended and the agent never joined |
| agent_error, agent_no_answer, agent_slow_answer | agent | agent/agent/failures.py |
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from livekit import api
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import (
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionParticipant,
)
from ..schemas import FailureDetail

logger = logging.getLogger(__name__)
settings = get_settings()

RECORDING_REFUSED = "recording_refused"
RECORDING_FAILED = "recording_failed"
RECORDING_MISSING = "recording_missing"
RECORDER_FAILED = "recorder_failed"
DROPPED_CONNECTION = "dropped_connection"
UNCLEAN_END = "unclean_end"
AGENT_MISSING = "agent_missing"
AGENT_ERROR = "agent_error"

FAILED_RECORDING_STATES = (RecordingState.FAILED, RecordingState.ABORTED)

# LiveKit reasons that mean "the connection broke". A hang-up is
# CLIENT_INITIATED; an ended call is ROOM_DELETED or ROOM_CLOSED.
_DROPPED_REASONS = frozenset(
    {
        "SERVER_SHUTDOWN",
        "STATE_MISMATCH",
        "JOIN_FAILURE",
        "SIGNAL_CLOSE",
        "CONNECTION_TIMEOUT",
        "MEDIA_FAILURE",
        "AGENT_ERROR",
    }
)


def error_code(exc: BaseException) -> str:
    """A short code for an exception. Never the message text."""
    code = getattr(exc, "code", None)
    raw = f"{type(exc).__name__}:{code}" if isinstance(code, str | int) else type(exc).__name__
    return re.sub(r"[^A-Za-z0-9_.:-]", "_", raw)[:80]


async def record(
    session_id: uuid.UUID,
    failure_type: str,
    dedupe_key: str,
    *,
    detail: FailureDetail | None = None,
    occurred_at: datetime | None = None,
    source: str = "backend",
) -> bool:
    """Write one failure. Returns True if it is new. Never raises."""
    try:
        async with AsyncSessionLocal() as db:
            count = await db.scalar(
                select(func.count()).where(SessionFailure.session_id == session_id)
            )
            if (count or 0) >= settings.failure_max_per_session:
                logger.warning("failure log full for session %s", session_id)
                return False
            result = await db.execute(
                insert(SessionFailure)
                .values(
                    session_id=session_id,
                    failure_type=failure_type,
                    source=source,
                    dedupe_key=dedupe_key[:200],
                    detail=(detail or FailureDetail()).model_dump(mode="json", exclude_none=True),
                    occurred_at=occurred_at or datetime.now(UTC),
                )
                .on_conflict_do_nothing(index_elements=["session_id", "dedupe_key"])
                .returning(SessionFailure.id)
            )
            new = result.scalar_one_or_none() is not None
            await db.commit()
        if new:
            logger.warning("session failure: %s session=%s", failure_type, session_id)
        return new
    except Exception:  # noqa: BLE001 -- logging must never break the call
        logger.exception("could not log failure %s for session %s", failure_type, session_id)
        return False


async def clear(session_id: uuid.UUID, dedupe_key: str) -> None:
    """Remove a failure that a later success made untrue. Never raises."""
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(
                delete(SessionFailure).where(
                    SessionFailure.session_id == session_id,
                    SessionFailure.dedupe_key == dedupe_key,
                )
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("could not clear failure %s for session %s", dedupe_key, session_id)


def egress_makes_composite() -> bool:
    return settings.room_composite_enabled and settings.recorder_mode != "own"


# --- recordings -------------------------------------------------------------


def _subject(kind: RecordingKind, role: ParticipantRole | None) -> str:
    return f"{kind.value}:{role.value}" if role else kind.value


def refused_key(kind: RecordingKind, role: ParticipantRole | None) -> str:
    return f"{RECORDING_REFUSED}:{_subject(kind, role)}"


def missing_key(kind: RecordingKind, role: ParticipantRole | None) -> str:
    return f"{RECORDING_MISSING}:{_subject(kind, role)}"


async def recording_refused(
    session_id: uuid.UUID,
    kind: RecordingKind,
    role: ParticipantRole | None,
    exc: BaseException,
) -> None:
    await record(
        session_id,
        RECORDING_REFUSED,
        refused_key(kind, role),
        detail=FailureDetail(kind=kind.value, role=role, code=error_code(exc)),
    )


async def recording_failed(rec: Recording) -> None:
    """Log ``rec`` if its egress failed. Other states: no action."""
    if rec.state not in FAILED_RECORDING_STATES:
        return
    await record(
        rec.session_id,
        RECORDING_FAILED,
        f"{RECORDING_FAILED}:{rec.egress_id}",
        detail=FailureDetail(kind=rec.kind.value, role=rec.role, code=rec.state.value),
        occurred_at=rec.ended_at,
    )


# --- connections ------------------------------------------------------------


async def participant_left(session_id: uuid.UUID, role: ParticipantRole, participant: Any) -> None:
    """Log a drop. A normal hang-up or a closed room is not a failure."""
    try:
        reason = api.DisconnectReason.Name(getattr(participant, "disconnect_reason", 0))
    except ValueError:  # a reason that this SDK version does not know
        return
    if reason in _DROPPED_REASONS:
        await _connection_failure(session_id, role, participant, reason)


async def connection_aborted(
    session_id: uuid.UUID, role: ParticipantRole, participant: Any
) -> None:
    await _connection_failure(session_id, role, participant, "CONNECTION_ABORTED")


async def _connection_failure(
    session_id: uuid.UUID, role: ParticipantRole, participant: Any, reason: str
) -> None:
    failure_type = AGENT_ERROR if role == ParticipantRole.AGENT else DROPPED_CONNECTION
    # The sid is new for each connection, so a second drop is a second row.
    subject = getattr(participant, "sid", "") or participant.identity
    await record(
        session_id,
        failure_type,
        f"{DROPPED_CONNECTION}:{subject}",
        detail=FailureDetail(role=role, code=reason, component="connection"),
    )


async def unclean_end(session_id: uuid.UUID, code: str) -> None:
    await record(session_id, UNCLEAN_END, UNCLEAN_END, detail=FailureDetail(code=code))


# --- end of session ---------------------------------------------------------


def _seconds(start: datetime | None, end: datetime | None) -> float:
    return max(0.0, (end - start).total_seconds()) if start and end else 0.0


async def check_finished_session(session_id: uuid.UUID) -> None:
    """Compare a finished session with what it must have. Never raises."""
    try:
        async with AsyncSessionLocal() as db:
            session = await db.get(Session, session_id)
            if session is None:
                return
            people = {
                p.role: p
                for p in (
                    await db.execute(
                        select(SessionParticipant).where(
                            SessionParticipant.session_id == session_id
                        )
                    )
                ).scalars()
            }
            recorded = {
                (r.kind, r.role)
                for r in (
                    await db.execute(select(Recording).where(Recording.session_id == session_id))
                ).scalars()
            }
            logged = set(
                (
                    await db.execute(
                        select(SessionFailure.dedupe_key).where(
                            SessionFailure.session_id == session_id
                        )
                    )
                ).scalars()
            )
        ended = session.ended_at or datetime.now(UTC)
        caller = people.get(ParticipantRole.CALLER)
        support = people.get(ParticipantRole.SUPPORT)
        if caller is None:
            await unclean_end(session_id, "caller_never_joined")
        # Test sessions without metered features have recording off and no agent.
        if not session.recording_enabled:
            return

        minimum = settings.failure_min_call_seconds
        expected: list[tuple[RecordingKind, ParticipantRole | None]] = []
        for person in (caller, support):
            if person and _seconds(person.joined_at, person.left_at or ended) >= minimum:
                expected.append((RecordingKind.PARTICIPANT, person.role))
        if caller and support and caller.joined_at and support.joined_at:
            together = _seconds(
                max(caller.joined_at, support.joined_at),
                min(caller.left_at or ended, support.left_at or ended),
            )
            if together >= minimum and egress_makes_composite():
                expected.append((RecordingKind.ROOM_COMPOSITE, None))
        for kind, role in expected:
            # A refused start already says why the file is missing.
            if (kind, role) not in recorded and refused_key(kind, role) not in logged:
                await record(
                    session_id,
                    RECORDING_MISSING,
                    missing_key(kind, role),
                    detail=FailureDetail(kind=kind.value, role=role),
                    occurred_at=ended,
                )

        if (
            caller
            and ParticipantRole.AGENT not in people
            and _seconds(caller.joined_at, caller.left_at or ended) >= minimum
        ):
            await record(session_id, AGENT_MISSING, AGENT_MISSING, occurred_at=caller.joined_at)
    except Exception:  # noqa: BLE001 -- logging must never break the call
        logger.exception("failure check failed for session %s", session_id)
