"""Recording consent: the text, its version, and the stored answers (#2619).

No call that connects people starts without it: every person (caller,
supporter, guest) answers the same question on every connect, also when
recording is off at that moment. The gate is on the server: without a stored
"yes" to the current text, a person gets no LiveKit token (so no audio or video
can be published) and no egress starts for that person. A "no" ends the
attempt.

The text and its version live together in this module, not in the environment:
a changed text needs a new version, and an old ``CONSENT_TEXT_VERSION`` in a
deployed .env must not label the new text. Never change a published text;
add a new version. History:

  v1.0  "... recorded and transcribed to help resolve your support request."
        Support callers only. Does not name development or training.
  v2.0  Names feedback, development and training, including AI models.
        Everyone, in every call.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Iterable
from typing import Any

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import metrics, schemas
from ..db import AsyncSessionLocal
from ..models import ConsentEvent
from .rate_limit import client_ip

CONSENT_TEXT_VERSION = "v2.0"
CONSENT_TEXT = (
    "This call will be recorded. We record video, audio, a transcript and any "
    "feedback you give, from everyone in the call. We use this to help you, to "
    "find and fix problems, and to develop and train our products, including AI "
    "models. Do you agree?"
)

# Versions whose text names development and training. A recording may be used
# for training only if every person in it accepted one of these.
TRAINING_CONSENT_VERSIONS = frozenset({"v2.0"})

CALLER, SUPPORT, GUEST = "caller", "support", "guest"


def training_allowed(versions: Iterable[str | None]) -> bool:
    """True only if there is at least one answer and all of them name training."""
    found = list(versions)
    return bool(found) and all(v in TRAINING_CONSENT_VERSIONS for v in found)


def prompt() -> dict[str, str]:
    return {"consent_text_version": CONSENT_TEXT_VERSION, "consent_text": CONSENT_TEXT}


def _refuse(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error": {"code": code, "message": message, "details": prompt()}},
    )


def required_error() -> HTTPException:
    """No answer yet, or an answer to an older text. ``details`` has the text to
    show; the client asks and sends the request again. Apps that cannot ask show
    ``message`` as it is, so it says what to do."""
    return _refuse(
        "consent_required",
        "Please update the app to join this call. Calls now need your consent to "
        "recording, and this app version cannot ask for it.",
    )


def declined_error() -> HTTPException:
    return _refuse(
        "consent_declined",
        "You did not agree to the recording, so the call did not start.",
    )


def _ip(request: Request) -> str | None:
    try:
        return str(ipaddress.ip_address(client_ip(request)))
    except ValueError:
        return None


def add_event(
    db: AsyncSession,
    request: Request,
    *,
    accepted: bool,
    version: str,
    role: str,
    session_id: uuid.UUID | None = None,
    call_id: str | None = None,
    identity: str | None = None,
    display_name: str | None = None,
    user_agent: str | None = None,
) -> ConsentEvent:
    """Add one answer (yes or no) to ``db``. The caller commits."""
    event = ConsentEvent(
        session_id=session_id,
        call_id=call_id,
        role=role,
        identity=identity,
        display_name=display_name,
        accepted=accepted,
        consent_text_version=version,
        ip_address=_ip(request),
        user_agent=user_agent or request.headers.get("user-agent"),
    )
    db.add(event)
    metrics.CONSENT_DECISIONS.labels(accepted=str(accepted)).inc()
    return event


async def check_answer(
    db: AsyncSession,
    request: Request,
    answer: schemas.ConsentRequest | None,
    **who: Any,
) -> None:
    """Gate for the join endpoints: store the answer and return only if it is a
    "yes" to the current text. Raises ``consent_required`` or
    ``consent_declined``; a "no" is committed before the raise."""
    if answer is None:
        raise required_error()
    if not answer.accepted:
        add_event(db, request, accepted=False, version=answer.consent_text_version, **who)
        await db.commit()
        raise declined_error()
    if answer.consent_text_version != CONSENT_TEXT_VERSION:
        raise required_error()
    add_event(db, request, accepted=True, version=answer.consent_text_version, **who)


async def session_version(db: AsyncSession, session_id: uuid.UUID, role: str) -> str | None:
    """Text version this person accepted for the session; None without a "yes"
    (no answer, or the last answer is "no")."""
    result = await db.execute(
        select(ConsentEvent)
        .where(ConsentEvent.session_id == session_id, ConsentEvent.role == role)
        .order_by(ConsentEvent.id.desc())
        .limit(1)
    )
    event = result.scalar_one_or_none()
    return event.consent_text_version if event is not None and event.accepted else None


async def call_versions(call_id: str, identities: Iterable[str]) -> dict[str, str]:
    """Accepted text version per identity in an open call."""
    wanted = list(identities)
    if not wanted:
        return {}
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ConsentEvent.identity, ConsentEvent.consent_text_version).where(
                ConsentEvent.call_id == call_id,
                ConsentEvent.identity.in_(wanted),
                ConsentEvent.accepted.is_(True),
            )
        )
        return {identity: version for identity, version in result.all() if identity}
