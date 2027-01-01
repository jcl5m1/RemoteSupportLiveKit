"""Email to the support team when a caller wants a person at a later time (#2909).

The request is in the database first; the row is the outbox. ``watch`` sends it. SMTP is
``smtplib`` of the Python standard library, in a thread, always with STARTTLS.

No email goes out two times:

- A worker claims a row: it moves ``next_attempt_at`` to the end of its claim. Another
  worker takes the row only after that, for example when the backend stopped.
- Directly before the text goes to the server, the row becomes ``sending``. From there on
  the server can have the email. If the worker stops then, or the connection breaks, the
  result is not known. The row becomes ``failed`` with the code ``result_unknown``, and a
  person looks in the mailbox. There is no new try.

The log and ``last_error`` have codes only: an answer of the server can hold an address.
"""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import format_datetime

from sqlalchemy import select, update

from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import AppointmentRequest, Session

logger = logging.getLogger("remote-support-backend")
settings = get_settings()

MAX_PER_SESSION = 3
SUBJECT = "ExpertHelp: a caller asks for an appointment"
POLL_SECONDS = 15.0
TIMEOUT_SECONDS = 20.0  # for each step of the SMTP dialog
CLAIM = timedelta(minutes=10)  # longer than all steps together
# 1, 5 and 30 minutes, then every 2 hours for 48 hours.
RETRY_MINUTES = (1, 5, 30, *[120] * 24)

_EMAIL = re.compile(
    r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)


def email_on() -> bool:
    return bool(settings.smtp_host and settings.mail_from and settings.support_mailbox)


# --- the text ------------------------------------------------------------


def _one_line(text: str | None) -> str:
    """A caller's words cannot make a new line that looks like one of ours."""
    printable = "".join(c if c.isprintable() else " " for c in text or "")
    return " ".join(printable.split()) or "-"


def _show_time(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def build(row: AppointmentRequest, session: Session) -> EmailMessage:
    link = (
        f"https://{settings.app_link_host}{settings.public_base_path.rstrip('/')}"
        "/support-web/questions/?show=appointments"
    )
    message = EmailMessage(policy=SMTP_POLICY)
    message["From"] = settings.mail_from
    message["To"] = settings.support_mailbox
    message["Subject"] = SUBJECT
    message["Date"] = format_datetime(row.created_at.astimezone(UTC))
    domain = settings.mail_from.rpartition("@")[2].strip("<> ") or "localhost"
    message["Message-ID"] = f"<appointment-{row.id}-{session.id}@{domain}>"
    message["Auto-Submitted"] = "auto-generated"
    # The only header with words of the caller, and only if they are an address.
    if len(row.contact) <= 200 and _EMAIL.fullmatch(row.contact):
        message["Reply-To"] = row.contact
    message.set_content(
        "A caller wants to speak with a person. No person was available in the call.\n"
        "Please contact the caller to confirm a time.\n\n"
        f"Caller:         {_one_line(session.caller_name)}\n"
        f"Preferred time: {_one_line(row.preferred_time)}\n"
        f"Contact:        {_one_line(row.contact)}\n"
        f"Question:       {_one_line(row.question)}\n\n"
        f"Time of the call: {_show_time(session.started_at or session.created_at)}\n"
        f"Call id:          {session.id}\n"
        f"All requests:     {link}\n\n"
        "The preferred time is in the caller's own words. The time zone is not known.\n",
        cte="quoted-printable",
    )
    return message


# --- SMTP, in a thread ---------------------------------------------------


def _tls_context() -> ssl.SSLContext:
    return ssl.create_default_context()  # checks the certificate and the host name


class _RecipientRefused(smtplib.SMTPResponseException):
    pass


def _open() -> smtplib.SMTP:
    """All steps before the text. An error here means: the server has no email."""
    smtp = smtplib.SMTP(
        settings.smtp_host,
        settings.smtp_port,
        local_hostname=settings.smtp_ehlo_name or None,
        timeout=TIMEOUT_SECONDS,
    )
    try:
        smtp.starttls(context=_tls_context())  # an error if the server has no TLS
        smtp.ehlo_or_helo_if_needed()
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password)
        code, answer = smtp.mail(_address(settings.mail_from))
        if code != 250:
            raise smtplib.SMTPResponseException(code, answer)
        code, answer = smtp.rcpt(_address(settings.support_mailbox))
        if code not in (250, 251):
            raise _RecipientRefused(code, answer)
        return smtp
    except BaseException:
        smtp.close()
        raise


def _address(text: str) -> str:
    """``Name <a@b>`` or ``a@b``."""
    return text.rpartition("<")[2].rstrip("> ").strip()


def _send_text(smtp: smtplib.SMTP, message: bytes) -> None:
    try:
        code, answer = smtp.data(message)
        if code != 250:
            raise smtplib.SMTPDataError(code, answer)
    finally:
        smtp.close()


def _code(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPResponseException):
        return f"smtp_{exc.smtp_code}"
    return type(exc).__name__


def _is_permanent(exc: Exception) -> bool:
    """Only a refused recipient or text. One wrong setting (login, sender, our address at
    the relay: 5.7.x) must not fail all requests: a person can correct it in 48 hours."""
    if not isinstance(exc, _RecipientRefused | smtplib.SMTPDataError):
        return False
    answer = exc.smtp_error
    text = answer if isinstance(answer, bytes) else str(answer).encode()
    return 500 <= exc.smtp_code < 600 and not text.lstrip().startswith(b"5.7.")


# --- the outbox ----------------------------------------------------------


@dataclass(frozen=True)
class _Claim:
    id: int
    attempt: int
    message: bytes


async def _claim() -> _Claim | None:
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        found = (
            await db.execute(
                select(AppointmentRequest, Session)
                .join(Session, Session.id == AppointmentRequest.session_id)
                .where(
                    AppointmentRequest.email_state == "pending",
                    AppointmentRequest.next_attempt_at <= now,
                )
                .order_by(AppointmentRequest.next_attempt_at, AppointmentRequest.id)
                .limit(1)
                .with_for_update(skip_locked=True, of=AppointmentRequest)
            )
        ).first()
        if found is None:
            return None
        row, session = found
        row.attempts += 1
        row.next_attempt_at = now + CLAIM
        claim = _Claim(row.id, row.attempts, build(row, session).as_bytes())
        await db.commit()
        return claim


async def _change(claim: _Claim, old_state: str, **values) -> bool:
    """False: the row is gone (purge), or another worker has it now."""
    async with AsyncSessionLocal() as db:
        changed = await db.execute(
            update(AppointmentRequest)
            .where(
                AppointmentRequest.id == claim.id,
                AppointmentRequest.attempts == claim.attempt,
                AppointmentRequest.email_state == old_state,
            )
            .values(**values)
            .returning(AppointmentRequest.id)
        )
        done = changed.scalar_one_or_none() is not None
        await db.commit()
        return done


async def _not_sent(claim: _Claim, old_state: str, exc: Exception) -> None:
    code = _code(exc)
    if _is_permanent(exc) or claim.attempt > len(RETRY_MINUTES):
        if await _change(claim, old_state, email_state="failed", last_error=code):
            logger.error("appointment email failed: request=%d code=%s", claim.id, code)
        return
    wait = timedelta(minutes=RETRY_MINUTES[claim.attempt - 1])
    await _change(
        claim,
        old_state,
        email_state="pending",
        last_error=code,
        next_attempt_at=datetime.now(UTC) + wait,
    )
    logger.warning(
        "appointment email not sent: request=%d attempt=%d code=%s", claim.id, claim.attempt, code
    )


async def _finish(claim: _Claim, smtp: smtplib.SMTP) -> None:
    """From ``sending`` to the result."""
    try:
        await asyncio.to_thread(_send_text, smtp, claim.message)
    except Exception as exc:  # noqa: BLE001
        if isinstance(exc, smtplib.SMTPResponseException) and 400 <= exc.smtp_code < 600:
            await _not_sent(claim, "sending", exc)  # a clear "no"
        elif await _change(claim, "sending", email_state="failed", last_error="result_unknown"):
            logger.error("appointment email failed: request=%d code=result_unknown", claim.id)
    else:
        await _change(
            claim, "sending", email_state="sent", sent_at=datetime.now(UTC), last_error=None
        )
        logger.info("appointment email sent: request=%d attempt=%d", claim.id, claim.attempt)


async def _give_up_unknown() -> None:
    """A worker stopped while it sent the text."""
    async with AsyncSessionLocal() as db:
        ids = (
            await db.execute(
                update(AppointmentRequest)
                .where(
                    AppointmentRequest.email_state == "sending",
                    AppointmentRequest.next_attempt_at <= datetime.now(UTC),
                )
                .values(email_state="failed", last_error="result_unknown")
                .returning(AppointmentRequest.id)
            )
        ).scalars().all()
        await db.commit()
    for request_id in ids:
        logger.error("appointment email failed: request=%d code=result_unknown", request_id)


async def send_due() -> int:
    """Try each email that is due. Returns the number of tries."""
    await _give_up_unknown()
    tries = 0
    while email_on() and (claim := await _claim()) is not None:
        tries += 1
        try:
            smtp = await asyncio.to_thread(_open)
        except Exception as exc:  # noqa: BLE001
            await _not_sent(claim, "pending", exc)
            continue
        if not await _change(claim, "pending", email_state="sending"):
            await asyncio.to_thread(smtp.close)
            continue
        finish = asyncio.create_task(_finish(claim, smtp))
        try:
            await asyncio.shield(finish)
        except asyncio.CancelledError:
            # The backend stops. A few seconds are mostly enough to know the result.
            await asyncio.wait({finish}, timeout=3.0)
            raise
    return tries


async def watch() -> None:
    while True:
        try:
            await send_due()
        except Exception as exc:  # noqa: BLE001
            # The type only: a database error has the values of the row.
            logger.error("appointment outbox: %s", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)
