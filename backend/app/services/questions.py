"""Questions of callers with the answer of the AI, from the transcript (#2907).

There is no second log. A question is a run of caller sentences; the answer is all that
the agent said before the next caller sentence. A purge of the transcript removes both.

Before a risky question the agent asks for the responsibility of the caller (#2906). The
risky question, the words about the responsibility and the answer after them are one entry.
Its result comes only from the stored record (services/responsibility.py), never from the
words.
"""

from __future__ import annotations

from datetime import datetime, timedelta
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
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import InstrumentedAttribute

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


_Text = ColumnElement[str] | InstrumentedAttribute[str]

# The clocks of the agent and of the server can be different by this.
CLOCK_DIFFERENCE = timedelta(seconds=5)


def _plain(text: _Text) -> ColumnElement[str]:
    one_space = func.regexp_replace(func.replace(text, "\u2019", "'"), r"\s+", " ", "g")
    return func.lower(func.btrim(one_space))


def _known(kind: str) -> list[str]:
    return [" ".join(w.replace("\u2019", "'").split()).lower() for w in KNOWN_TEXTS[kind]]


def _can_be_fixed(text: _Text) -> ColumnElement[bool]:
    """A cheap check before the exact one. Each text that ``_is_fixed`` finds has the
    first MIN_CUT_CHARS characters of a known text. ``_`` stands for the two apostrophes
    and ``%`` for any space."""
    starts = {known[:MIN_CUT_CHARS] for kind in KNOWN_TEXTS for known in _known(kind)}
    return or_(
        *(text.ilike("%" + "%".join(s.replace("'", "_").split()) + "%") for s in sorted(starts))
    )


def _is_fixed(kind: str, plain: ColumnElement[str]) -> ColumnElement[bool]:
    checks: list[ColumnElement[bool]] = []
    for known in _known(kind):
        checks.append(func.strpos(plain, known) > 0)
        checks.append(
            and_(func.length(plain) >= MIN_CUT_CHARS, func.starts_with(literal(known), plain))
        )
    return or_(*checks)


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
    u = TranscriptUtterance
    zero = func.coalesce(Session.started_at, Session.created_at)
    at = zero + u.start_ms * literal(timedelta(milliseconds=1))

    # 0. The calls that can have a row of the result. Each condition is a question to an
    # index, or it makes the next steps much smaller.
    calls = select(Session.id, zero.label("zero")).where(Session.state != SessionState.PURGED)
    said_in_call = select(u.id).where(u.session_id == Session.id)
    if since is not None:
        calls = calls.where(said_in_call.where(at >= since).exists())
    if until is not None:
        calls = calls.where(said_in_call.where(at < until).exists())
    if before is not None:
        calls = calls.where(said_in_call.where(at <= before[0]).exists())
    if show not in ("no_answer", "all"):
        calls = calls.where(
            Session.id.in_(
                select(u.session_id).where(
                    u.role == ParticipantRole.AGENT, _can_be_fixed(u.text)
                )
            )
        )
    call = calls.subquery()

    # 1. The sentences, with a mark where the caller starts to speak.
    caller = u.role == ParticipantRole.CALLER
    previous = func.lag(u.role).over(partition_by=u.session_id, order_by=(u.start_ms, u.id))
    said = (
        select(
            u.id,
            u.session_id,
            u.role,
            u.text,
            u.start_ms,
            (call.c.zero + u.start_ms * literal(timedelta(milliseconds=1))).label("at"),
            # One time for each sentence, and only if it can be a fixed text.
            case(
                (and_(u.role == ParticipantRole.AGENT, _can_be_fixed(u.text)), _plain(u.text))
            ).label("plain"),
            case(
                (and_(caller, previous.is_distinct_from(ParticipantRole.CALLER)), 1), else_=0
            ).label("starts"),
        )
        .join(call, call.c.id == u.session_id)
        .where(func.btrim(u.text) != "")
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
                    func.bool_or(_is_fixed(kind, numbered.c.plain)), False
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
        .cte("entry")
    )

    # 4. The record of each risky question. The record names the question. If the words are
    # not the same, take the last risky question before the record. The newest record of a
    # question counts.
    risky = select(entry.c.id, entry.c.session_id, entry.c.asked_at, entry.c.question).where(
        entry.c.risky
    ).subquery()
    pairs = (
        select(
            risky.c.id.label("entry_id"),
            AgentEvent.id,
            AgentEvent.event_type,
            AgentEvent.payload,
            AgentEvent.occurred_at,
            func.row_number()
            .over(
                partition_by=AgentEvent.id,
                order_by=(
                    (_plain(risky.c.question) == _plain(AgentEvent.payload["question"].astext))
                    .desc(),
                    (risky.c.asked_at <= AgentEvent.occurred_at).desc(),
                    risky.c.asked_at.desc(),
                    risky.c.id.desc(),
                ),
            )
            .label("choice"),
        )
        .join(risky, risky.c.session_id == AgentEvent.session_id)
        .where(
            AgentEvent.event_type.in_(EVENT_TYPES),
            risky.c.asked_at <= AgentEvent.occurred_at + CLOCK_DIFFERENCE,
        )
        .subquery()
    )
    record = (
        select(pairs.c.entry_id, pairs.c.event_type, pairs.c.payload)
        .where(pairs.c.choice == 1)
        .distinct(pairs.c.entry_id)
        .order_by(pairs.c.entry_id, pairs.c.occurred_at.desc(), pairs.c.id.desc())
        .subquery()
    )
    e = entry.c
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
        .select_from(entry.outerjoin(record, record.c.entry_id == e.id))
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
        result = result.where(q.c.asked_at >= since)
    if until is not None:
        result = result.where(q.c.asked_at < until)
    if before is not None:
        last_at, last_id = before
        result = result.where(
            or_(q.c.asked_at < last_at, and_(q.c.asked_at == last_at, q.c.id < last_id))
        )
    return result
