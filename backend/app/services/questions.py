"""Questions of callers with the answer of the AI, from the transcript (#2907).

There is no second log. A question is a run of caller sentences; the answer is all that
the agent said before the next caller sentence. A purge of the transcript removes both.

Before a risky question the agent asks for the responsibility of the caller (#2906). The
risky question, the words about the responsibility and the answer after them are one entry.
Its result comes only from the stored record (services/responsibility.py), never from the
words.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    and_,
    case,
    func,
    literal,
    not_,
    or_,
    select,
    true,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by

from ..models import AgentEvent, ParticipantRole, Session, SessionState, TranscriptUtterance
from .responsibility import ACCEPTED, DECLINED, EVENT_TYPES

# Each fixed text that an agent release ever used (agent/agent/plan.py: DECLINED_TEXT,
# RISK_QUESTION, RISK_REPEAT). Add a new wording. Never remove an old one: the old calls
# have it.
KNOWN_TEXTS = {
    "emergency": (
        "I can't help with that. If this is an emergency, please contact your local "
        "emergency services.",
    ),
    "risky": (
        "This can be risky, and I can be wrong. Do you want me to connect you with a person "
        "who can guide you? Or, to go on with me, please say: Yes, I accept sole "
        "responsibility for my actions.",
    ),
    "repeat": (
        "To continue, please say the full sentence: Yes, I accept sole responsibility for "
        "my actions.",
    ),
}
# A caller can interrupt a fixed text. Then the transcript has only its start.
MIN_CUT_CHARS = len("I can't help")

Show = Literal["review", "emergency", "accepted", "not_accepted", "no_record", "no_answer", "all"]


def _plain(text: ColumnElement[str]) -> ColumnElement[str]:
    one_space = func.regexp_replace(func.replace(text, "\u2019", "'"), r"\s+", " ", "g")
    return func.lower(func.btrim(one_space))


def _is_fixed(kind: str, text: ColumnElement[str]) -> ColumnElement[bool]:
    said = _plain(text)
    checks: list[ColumnElement[bool]] = []
    for wording in KNOWN_TEXTS[kind]:
        known = " ".join(wording.replace("\u2019", "'").split()).lower()
        checks.append(func.strpos(said, known) > 0)
        checks.append(
            and_(func.length(said) >= MIN_CUT_CHARS, func.starts_with(literal(known), said))
        )
    return or_(*checks)


def _utc(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def query(
    *,
    show: Show = "review",
    search: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
    before: tuple[datetime, int] | None = None,
) -> Select[Any]:
    """Newest first. ``until`` is not included. ``before``: the time and the id of the
    last row of the previous page."""
    # 1. The sentences, with a mark where the caller starts to speak.
    u = TranscriptUtterance
    caller = u.role == ParticipantRole.CALLER
    previous = func.lag(u.role).over(partition_by=u.session_id, order_by=(u.start_ms, u.id))
    said = (
        select(
            u.id,
            u.session_id,
            u.role,
            u.text,
            u.start_ms,
            (
                func.coalesce(Session.started_at, Session.created_at)
                + u.start_ms * literal(timedelta(milliseconds=1))
            ).label("at"),
            case(
                (and_(caller, previous.is_distinct_from(ParticipantRole.CALLER)), 1), else_=0
            ).label("starts"),
        )
        .join(Session, Session.id == u.session_id)
        .where(Session.state != SessionState.PURGED, func.btrim(u.text) != "")
        .subquery()
    )
    numbered = select(
        said,
        func.sum(said.c.starts, type_=Integer)
        .over(partition_by=said.c.session_id, order_by=(said.c.start_ms, said.c.id))
        .label("turn"),
    ).subquery()

    # 2. The turns: what the caller said, and then the agent.
    by_caller = numbered.c.role == ParticipantRole.CALLER
    by_agent = numbered.c.role == ParticipantRole.AGENT
    words = func.string_agg(
        numbered.c.text, aggregate_order_by(literal(" "), numbered.c.start_ms, numbered.c.id)
    )
    turn = (
        select(
            numbered.c.session_id,
            numbered.c.turn,
            func.min(numbered.c.id).filter(by_caller).label("id"),
            func.min(numbered.c.at).filter(by_caller).label("asked_at"),
            words.filter(by_caller).label("question"),
            words.filter(by_agent).label("answer"),
            *(
                func.coalesce(
                    func.bool_or(_is_fixed(kind, numbered.c.text)).filter(by_agent), False
                ).label(kind)
                for kind in KNOWN_TEXTS
            ),
            func.bool_or(numbered.c.role == ParticipantRole.SUPPORT).label("supporter"),
        )
        .where(numbered.c.turn > 0)  # 0: the greeting, before the first question
        .group_by(numbered.c.session_id, numbered.c.turn)
        .subquery()
    )

    # 3. The entries: a turn, and with it the words about the responsibility. A reply that
    # is itself a risky question or an emergency starts a new entry.
    asked_before = func.lag(or_(turn.c.risky, turn.c.repeat)).over(
        partition_by=turn.c.session_id, order_by=turn.c.turn
    )
    is_reply = and_(
        func.coalesce(asked_before, False), not_(turn.c.risky), not_(turn.c.emergency)
    )
    marked = select(turn, case((is_reply, 0), else_=1).label("first")).subquery()
    grouped = select(
        marked,
        func.sum(marked.c.first, type_=Integer)
        .over(partition_by=marked.c.session_id, order_by=marked.c.turn)
        .label("entry"),
    ).subquery()
    first = grouped.c.first == 1
    by_turn = grouped.c.turn
    entry = (
        select(
            grouped.c.session_id,
            func.min(grouped.c.id).label("id"),
            func.min(grouped.c.asked_at).label("asked_at"),
            func.max(grouped.c.question).filter(first).label("question"),
            func.max(grouped.c.answer).filter(first).label("answer"),
            func.coalesce(
                func.jsonb_agg(
                    aggregate_order_by(
                        func.jsonb_build_array(grouped.c.question, grouped.c.answer), by_turn
                    )
                ).filter(not_(first)),
                literal([], AgentEvent.payload.type),
            ).label("replies"),
            func.string_agg(
                func.concat_ws(" ", grouped.c.question, grouped.c.answer),
                aggregate_order_by(literal(" "), by_turn),
            ).label("words"),
            func.bool_or(grouped.c.emergency).label("emergency"),
            func.bool_or(grouped.c.risky).label("risky"),
            func.bool_or(grouped.c.supporter).label("supporter_spoke"),
            # The last words of the caller got no answer.
            func.array_agg(
                aggregate_order_by(grouped.c.answer.is_(None), by_turn.desc())
            )[1].label("no_answer"),
        )
        .group_by(grouped.c.session_id, grouped.c.entry)
        .subquery()
    )

    # 4. The record after this risky question and before the next one of the call.
    next_risky = select(
        entry,
        func.min(entry.c.asked_at)
        .filter(entry.c.risky)
        .over(
            partition_by=entry.c.session_id,
            order_by=(entry.c.asked_at, entry.c.id),
            rows=(1, None),
        )
        .label("next_risky_at"),
    ).subquery()
    e = next_risky.c
    record = (
        select(AgentEvent.event_type, AgentEvent.payload)
        .where(
            e.risky,
            AgentEvent.session_id == e.session_id,
            AgentEvent.event_type.in_(EVENT_TYPES),
            AgentEvent.occurred_at >= e.asked_at,
            or_(e.next_risky_at.is_(None), AgentEvent.occurred_at < e.next_risky_at),
        )
        .order_by(AgentEvent.occurred_at.desc(), AgentEvent.id.desc())
        .limit(1)
        .lateral()
    )
    q = (
        select(
            e.id,
            e.session_id,
            e.asked_at,
            e.question,
            e.answer,
            e.replies,
            e.words,
            e.emergency,
            e.supporter_spoke,
            e.no_answer,
            record.c.payload.label("record"),
            case(
                (record.c.event_type == ACCEPTED, "accepted"),
                (record.c.event_type == DECLINED, "not_accepted"),
                (e.risky, "no_record"),
            ).label("risk"),
        )
        .select_from(next_risky.outerjoin(record, true()))
        .subquery()
    )

    result = select(q).order_by(q.c.asked_at.desc(), q.c.id.desc())
    if show == "review":
        result = result.where(or_(q.c.emergency, q.c.risk.is_not(None)))
    elif show == "emergency":
        result = result.where(q.c.emergency)
    elif show == "no_answer":
        result = result.where(q.c.no_answer)
    elif show != "all":
        result = result.where(q.c.risk == show)
    if search := search.strip():
        result = result.where(
            or_(
                q.c.words.icontains(search, autoescape=True),
                q.c.record["words"].astext.icontains(search, autoescape=True),
            )
        )
    if since is not None:
        result = result.where(q.c.asked_at >= _utc(since))
    if until is not None:
        result = result.where(q.c.asked_at < _utc(until))
    if before is not None:
        at, last_id = before
        result = result.where(
            or_(q.c.asked_at < at, and_(q.c.asked_at == at, q.c.id < last_id))
        )
    return result
