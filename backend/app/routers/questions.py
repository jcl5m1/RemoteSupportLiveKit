"""Questions of callers and the answers of the AI, for review (#2907). Read only.

The page is static/support-web/questions/index.html.
"""

from __future__ import annotations

import base64
import csv
import io
from collections import Counter
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import Row, Select, func, select, union
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import schemas
from ..db import AsyncSessionLocal
from ..deps import SupportTokenPayload, require_support_user
from ..models import SessionFailure, SessionFeedback
from ..services import media_access, questions
from ..times import Moment

admin_router = APIRouter(prefix="/v1/admin/questions", tags=["questions"])

MAX_CSV_ROWS = 5000
STATEMENT_TIMEOUT_MS = 8000
QUERY_CANCELED = "57014"  # code of Postgres
# A spreadsheet runs a cell that starts with one of these. The wide forms count too.
_FORMULA_STARTS = tuple("=+-@\uff1d\uff0b\uff0d\uff20")

Support = Annotated[SupportTokenPayload, Depends(require_support_user)]
# Postgres has no text with a zero character.
Search = Annotated[str, Query(max_length=200, pattern=r"^[^\x00]*$")]


async def _run(db: AsyncSession, query: Select[Any]) -> Sequence[Row[Any]]:
    """The list reads many transcripts. It must not hold up the calls."""
    limit = func.set_config("statement_timeout", str(STATEMENT_TIMEOUT_MS), True)
    await db.execute(select(limit))  # only for this transaction
    try:
        rows: Sequence[Row[Any]] = (await db.execute(query)).all()
        return rows
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != QUERY_CANCELED:
            raise
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error": {
                    "code": "too_slow",
                    "message": "Too many calls to search. Set the dates.",
                    "details": {},
                }
            },
        ) from None


def _follow_up(row: Any) -> list[tuple[Literal["caller", "agent"], str]]:
    """The words after the question about the responsibility."""
    lines: list[tuple[Literal["caller", "agent"], str]] = []
    for caller, agent in row.replies:
        lines.append(("caller", caller))
        if agent is not None:
            lines.append(("agent", agent))
    return lines


def _encode(at: datetime, row_id: int) -> str:
    return base64.urlsafe_b64encode(f"{at.isoformat()},{row_id}".encode()).decode()


def _decode(cursor: str) -> tuple[datetime, int]:
    try:
        at, _, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition(",")
        when, last = datetime.fromisoformat(at), int(row_id)
        if when.tzinfo is None or not 2000 <= when.year <= 2100 or not 0 <= last < 2**63:
            raise ValueError("not one of our cursors")
        return when, last
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {"code": "invalid_cursor", "message": "Invalid cursor", "details": {}}
            },
        ) from exc


@admin_router.get("", response_model=schemas.QuestionPage)
async def list_questions(
    support: Support,
    show: questions.Show = "review",
    q: Search = "",
    since: Moment | None = None,
    until: Moment | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: str | None = None,
) -> schemas.QuestionPage:
    """Questions, newest first. ``cursor`` is ``next_cursor`` of the previous page."""
    query = questions.query(
        show=show, search=q, since=since, until=until, before=_decode(cursor) if cursor else None
    )
    async with AsyncSessionLocal() as db:
        found = await _run(db, query.limit(limit + 1))
        rows = found[:limit]
        ids = {r.session_id for r in rows}
        # The page of a call (support-web/failures) exists only for these sessions.
        with_page = set(
            (
                await db.execute(
                    union(
                        *(select(m.session_id).where(m.session_id.in_(ids))
                        for m in (SessionFailure, SessionFeedback))
                    )
                )
            ).scalars()
        )
    await media_access.record_sessions(
        support.email, "questions", Counter(r.session_id for r in rows)
    )
    return schemas.QuestionPage(
        questions=[
            schemas.QuestionOut(
                id=r.id,
                session_id=r.session_id,
                asked_at=r.asked_at,
                question=r.question,
                answer=r.answer,
                follow_up=[schemas.QuestionLine(role=w, text=t) for w, t in _follow_up(r)],
                emergency=r.emergency,
                risk=r.risk,
                responsibility=r.record,
                no_answer=r.no_answer,
                supporter_spoke=r.supporter_spoke,
                has_call_page=r.session_id in with_page,
            )
            for r in rows
        ],
        next_cursor=(
            _encode(rows[-1].asked_at, rows[-1].id) if len(found) > limit else None
        ),
    )


_RISK_NAMES = {
    "accepted": "accepted", "not_accepted": "not accepted", "no_record": "record missing",
}


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def _cell(text: str) -> str:
    """A caller's words must not become a formula in a spreadsheet."""
    if text.lstrip().startswith(_FORMULA_STARTS) or text[:1] in ("\t", "\r", "\n"):
        return "'" + text
    return text


@admin_router.get("/export.csv", response_class=Response)
async def export_questions(
    support: Support,
    show: questions.Show = "review",
    q: Search = "",
    since: Moment | None = None,
    until: Moment | None = None,
) -> Response:
    """The same list as a CSV file, at most 5000 rows. The header ``X-Truncated: true``
    says that there are more."""
    query = questions.query(show=show, search=q, since=since, until=until)
    async with AsyncSessionLocal() as db:
        found = await _run(db, query.limit(MAX_CSV_ROWS + 1))
    rows = found[:MAX_CSV_ROWS]
    await media_access.record_sessions(
        support.email, "questions_csv", Counter(r.session_id for r in rows)
    )
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        ["Time", "Call", "Emergency (declined)", "Responsibility", "Question", "Answer",
         "Words after the answer", "Responsibility: exact words", "Responsibility: text version",
         "Responsibility: time", "No answer", "Supporter spoke"]
    )
    for r in rows:
        record = r.record or {}
        after = "\n".join(f"{'Caller' if w == 'caller' else 'AI'}: {t}" for w, t in _follow_up(r))
        writer.writerow(
            [
                r.asked_at.isoformat(timespec="seconds"),
                str(r.session_id),
                _yes(r.emergency),
                _RISK_NAMES.get(r.risk, ""),
                *map(_cell, (r.question, r.answer or "", after, record.get("words", ""))),
                _cell(record.get("text_version", "")),
                record.get("occurred_at", ""),
                _yes(r.no_answer),
                _yes(r.supporter_spoke),
            ]
        )
    return Response(
        content="\ufeff" + out.getvalue(),  # the mark tells Excel that it is UTF-8
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="questions.csv"',
            "X-Truncated": "true" if len(found) > MAX_CSV_ROWS else "false",
        },
    )
