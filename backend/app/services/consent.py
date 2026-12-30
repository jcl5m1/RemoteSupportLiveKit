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
        Everyone, in every call that can be recorded.
  translation-v1.0-draft
        Translation calls only (#2641). They are not recorded, so v2.0 would be
        false there. The user has not accepted this text yet: keep
        ``TRANSLATION_CALLS_ENABLED`` off in production until then.
"""

from __future__ import annotations

import ipaddress
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Question:
    """One consent text with its version, and the messages of its refusals."""

    version: str
    text: str
    # For apps that cannot ask, so it says what to do.
    required: str
    declined: str


RECORDING = Question(
    version=CONSENT_TEXT_VERSION,
    text=CONSENT_TEXT,
    required="Please update the app to join this call. Calls now need your consent to "
    "recording, and this app version cannot ask for it.",
    declined="You did not agree to the recording, so the call did not start.",
)

# True only while a translation call has no egress, its job has no
# ``session_id`` (which would store the transcript), and the worker writes no
# speech text to its log. Change one of these: write a new text first.
TRANSLATION = Question(
    version="translation-v1.0-draft",
    text=(
        "AI translates this call. We send your voice and your words to AI services, "
        "also to services of other companies. They change your speech to text, "
        "translate it, and speak the translation. The other people in the call can get "
        "your voice, your words and the translation. We do not record this call, and "
        "we do not save the text. Do you agree?"
    ),
    required="Please update the app to join this call. Translation calls now need your "
    "consent, and this app version cannot ask for it.",
    declined="You did not agree, so the call did not start.",
)

# Versions whose text names development and training. A recording may be used
# for training only if every person in it accepted one of these.
TRAINING_CONSENT_VERSIONS = frozenset({"v2.0"})

CALLER, SUPPORT, GUEST = "caller", "support", "guest"


def training_allowed(versions: Iterable[str | None]) -> bool:
    """True only if there is at least one answer and all of them name training."""
    found = list(versions)
    return bool(found) and all(v in TRAINING_CONSENT_VERSIONS for v in found)


def prompt(question: Question = RECORDING) -> dict[str, str]:
    return {"consent_text_version": question.version, "consent_text": question.text}


def _refuse(code: str, message: str, question: Question) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"error": {"code": code, "message": message, "details": prompt(question)}},
    )


def required_error(question: Question = RECORDING) -> HTTPException:
    """No answer yet, or an answer to an older text. ``details`` has the text to
    show; the client asks and sends the request again."""
    return _refuse("consent_required", question.required, question)


def declined_error(question: Question = RECORDING) -> HTTPException:
    return _refuse("consent_declined", question.declined, question)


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
    question: Question = RECORDING,
    **who: Any,
) -> None:
    """Gate for the join endpoints: store the answer and return only if it is a
    "yes" to the current text. Raises ``consent_required`` or
    ``consent_declined``; a "no" is committed before the raise."""
    if answer is None:
        raise required_error(question)
    if not answer.accepted:
        add_event(db, request, accepted=False, version=answer.consent_text_version, **who)
        await db.commit()
        raise declined_error(question)
    if answer.consent_text_version != question.version:
        raise required_error(question)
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
