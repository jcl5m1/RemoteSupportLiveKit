"""SQLAlchemy models. Schema reference: docs/03-data-model.md.

STUB: enums and columns are declared to match the doc; relationships,
constraints and the Alembic migration are Phase 1 work.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SessionState(str, enum.Enum):
    PENDING = "pending"
    CONSENT_DECLINED = "consent_declined"
    ACTIVE = "active"
    COMPLETED = "completed"
    FAILED = "failed"
    PURGED = "purged"


class ParticipantRole(str, enum.Enum):
    CALLER = "caller"
    SUPPORT = "support"
    AGENT = "agent"


class AgentMode(str, enum.Enum):
    SOLO = "SOLO"
    ASSISTED = "ASSISTED"
    WRAP_UP = "WRAP_UP"


class RecordingKind(str, enum.Enum):
    # Legacy: one Track Egress per track. Sessions recorded before #2318 keep
    # these rows; new sessions do not create them.
    TRACK_VIDEO = "track_video"
    TRACK_AUDIO = "track_audio"
    ROOM_COMPOSITE = "room_composite"
    # One Participant Egress per human: camera + mic in one MP4.
    PARTICIPANT = "participant"
    # The agent's own voice, saved by the agent worker (#2632). No egress: its
    # ``egress_id`` is ``agent-voice:<recording id>``.
    AGENT_VOICE = "agent_voice"


class RecordingState(str, enum.Enum):
    STARTING = "starting"
    ACTIVE = "active"
    ENDING = "ending"
    COMPLETE = "complete"
    FAILED = "failed"
    ABORTED = "aborted"


class UtteranceSource(str, enum.Enum):
    AGENT_STT = "agent_stt"      # caller speech via AgentSession
    SUPPORT_STT = "support_stt"  # support speech via parallel stream
    AGENT_LLM = "agent_llm"      # the agent's own reply


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    room_name: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    state: Mapped[SessionState] = mapped_column(
        Enum(
            SessionState,
            name="session_state",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=SessionState.PENDING,
    )

    join_code: Mapped[str | None] = mapped_column(String(6))
    join_code_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The first supporter uses up the code (#2624).
    join_code_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # SHA-256 of the private token that lets the supporter's device reconnect.
    support_token_hash: Mapped[str | None] = mapped_column(Text)

    caller_identity: Mapped[str | None] = mapped_column(Text)
    caller_name: Mapped[str | None] = mapped_column(Text)
    support_identity: Mapped[str | None] = mapped_column(Text)
    # None: a supporter without sign-in.
    support_user_id: Mapped[str | None] = mapped_column(Text)

    ai_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    agent_mode: Mapped[AgentMode] = mapped_column(
        Enum(
            AgentMode,
            name="agent_mode",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=AgentMode.SOLO,
    )
    metadata_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    recording_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The caller's app, for example 261229_062715 and android. None: unknown.
    app_version: Mapped[str | None] = mapped_column(Text)
    app_platform: Mapped[str | None] = mapped_column(Text)

    # Zero point for every transcript offset. Written once, never updated.
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    transcript_exported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        # A code only needs to be unique among sessions that can still be joined.
        Index(
            "ux_sessions_active_join_code",
            "join_code",
            unique=True,
            postgresql_where=text("state IN ('pending','active') AND join_code IS NOT NULL"),
        ),
        Index("ix_sessions_state_created", "state", "created_at"),
    )


class SessionParticipant(Base):
    __tablename__ = "session_participants"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[ParticipantRole] = mapped_column(
        Enum(
            ParticipantRole,
            name="participant_role",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    identity: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str | None] = mapped_column(Text)
    # Supporter: False without a Google sign-in. None for the caller and the agent.
    verified: Mapped[bool | None] = mapped_column(Boolean)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    left_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        # Enforces FR-1.8: one caller, one support, one agent per session.
        Index("ux_participants_session_role", "session_id", "role", unique=True),
    )


class Recording(Base):
    __tablename__ = "recordings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    egress_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    kind: Mapped[RecordingKind] = mapped_column(
        Enum(
            RecordingKind,
            name="recording_kind",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    role: Mapped[ParticipantRole | None] = mapped_column(
        Enum(
            ParticipantRole,
            name="participant_role",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    track_sid: Mapped[str | None] = mapped_column(Text)
    state: Mapped[RecordingState] = mapped_column(
        Enum(
            RecordingState,
            name="recording_state",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    gcs_uri: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(Text)
    duration_ms: Mapped[int | None] = mapped_column(BigInteger)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(Text)
    # Consent text the recorded people accepted (services/consent.py). Only
    # versions in TRAINING_CONSENT_VERSIONS allow use for training.
    consent_text_version: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_recordings_session", "session_id"),)


class TranscriptUtterance(Base):
    __tablename__ = "transcript_utterances"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    # Agent-generated ULID. Makes the ingest endpoint idempotent so the agent's
    # retry loop is free.
    client_utterance_id: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[ParticipantRole] = mapped_column(
        Enum(
            ParticipantRole,
            name="participant_role",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    identity: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[UtteranceSource] = mapped_column(
        Enum(
            UtteranceSource,
            name="utterance_source",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
    )
    start_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_ms: Mapped[int | None] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    # Denormalized so the exported transcript is self-explaining without a join.
    agent_mode: Mapped[AgentMode | None] = mapped_column(
        Enum(
            AgentMode,
            name="agent_mode",
            values_callable=lambda e: [m.value for m in e],
        )
    )
    ai_enabled: Mapped[bool | None] = mapped_column(Boolean)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ux_utterance_idem", "session_id", "client_utterance_id", unique=True),
        Index("ix_utterance_session_time", "session_id", "start_ms"),
    )


class AgentEvent(Base):
    __tablename__ = "agent_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        # Makes a retry of the agent free. Events without this id are never equal.
        Index(
            "ux_agent_events_client_event",
            "session_id",
            text("(payload ->> 'client_event_id')"),
            unique=True,
        ),
    )


class SessionFailure(Base):
    """One failure in a support session (#2616). See services/failures.py.

    ``detail`` holds only codes and numbers, never speech or error text.
    ``dedupe_key`` makes every write idempotent within the session.
    """

    __tablename__ = "session_failures"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    # Text, not a Postgres enum: a new failure type needs no migration.
    failure_type: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)  # backend | agent
    dedupe_key: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ux_session_failures_key", "session_id", "dedupe_key", unique=True),
        Index("ix_session_failures_time", "occurred_at"),
    )


class MediaAccess(Base):
    """Who opened which recordings, photos or transcripts, and when (#2628).

    No foreign key: an entry stays after the session is deleted. ``target`` is
    ``session/<id>`` or ``call/<id>``.
    """

    __tablename__ = "media_access"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    accessed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    viewer: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    target: Mapped[str] = mapped_column(Text, nullable=False)
    items: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (Index("ix_media_access_target", "target", "accessed_at"),)


class SessionFeedback(Base):
    """What a caller said after the word "feedback" (#2617, agent/agent/feedback.py).

    ``client_feedback_id`` comes from the agent, so a retry or a longer comment
    changes the same row.
    """

    __tablename__ = "session_feedback"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    client_feedback_id: Mapped[str] = mapped_column(Text, nullable=False)
    comment: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)  # complete | partial
    # From sessions.started_at, as the transcript. For the time in a recording,
    # use occurred_at - recordings.started_at.
    start_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    end_ms: Mapped[int | None] = mapped_column(BigInteger)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_question: Mapped[str | None] = mapped_column(Text)
    last_answer: Mapped[str | None] = mapped_column(Text)
    agent_mode: Mapped[str | None] = mapped_column(Text)
    ai_enabled: Mapped[bool | None] = mapped_column(Boolean)
    # The consent text that the caller accepted for this session. Written once.
    # training_allowed is false unless that text names training.
    consent_text_version: Mapped[str | None] = mapped_column(Text)
    training_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("ux_session_feedback_id", "session_id", "client_feedback_id", unique=True),
        Index("ix_session_feedback_time", "occurred_at"),
    )


class ConsentEvent(Base):
    """One person's answer to the recording question (services/consent.py).
    Support sessions set ``session_id``, open calls set ``call_id``."""

    __tablename__ = "consent_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE")
    )
    call_id: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, nullable=False, server_default="caller")
    identity: Mapped[str | None] = mapped_column(Text)  # None: refused an open call
    display_name: Mapped[str | None] = mapped_column(Text)
    accepted: Mapped[bool] = mapped_column(Boolean, nullable=False)
    consent_text_version: Mapped[str] = mapped_column(Text, nullable=False)
    ip_address: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None] = mapped_column(Text)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "session_id IS NOT NULL OR call_id IS NOT NULL", name="ck_consent_events_target"
        ),
        Index("ix_consent_events_session", "session_id", "role"),
        Index("ix_consent_events_call", "call_id", "identity"),
    )


class DataPurge(Base):
    __tablename__ = "data_purges"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    requested_by: Mapped[str] = mapped_column(Text, nullable=False)
    objects_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    utterances_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RateLimit(Base):
    __tablename__ = "rate_limits"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), primary_key=True
    )
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (Index("ix_rate_limits_window", "window_start"),)


class JoinFailure(Base):
    """One wrong join code (services/join_guard.py). Kept for one day."""

    __tablename__ = "join_failures"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    signed_in: Mapped[bool] = mapped_column(Boolean, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_join_failures_time", "occurred_at", "address"),)


class JoinAlarm(Base):
    """Too many wrong join codes. While a row has no ``cleared_at``, supporters
    must sign in."""

    __tablename__ = "join_alarms"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    raised_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    wrong_tries: Mapped[int] = mapped_column(Integer, nullable=False)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SupportDuty(Base):
    """A signed-in supporter who used the page of waiting callers (#2666). Off
    until the person switches it on."""

    __tablename__ = "support_duty"

    user_id: Mapped[str] = mapped_column(Text, primary_key=True)
    # To check the allowlist again before each alert.
    email: Mapped[str] = mapped_column(Text, nullable=False)
    on_duty: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Last request of the open page.
    page_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The same, while its sound is on: this page rings by itself, without web push.
    page_rings_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PushSubscription(Base):
    """One browser of a supporter that gets web push (services/web_push.py)."""

    __tablename__ = "push_subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        Text, ForeignKey("support_duty.user_id", ondelete="CASCADE"), nullable=False
    )
    # The secret address of this browser at its push service. Never log it.
    endpoint: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (Index("ix_push_subscriptions_user", "user_id"),)


class SupportRequest(Base):
    """A caller asked for a support person (#2666). One row for each call."""

    __tablename__ = "support_requests"

    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), primary_key=True
    )
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The last time that supporters were alerted, how often, and how many people
    # the last alert reached (None: not known, or not known yet).
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    alerts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alerted_people: Mapped[int | None] = mapped_column(Integer)


class AppointmentRequest(Base):
    """A caller wants a person at a later time (#2909). The row is also the outbox of the
    email to the support team, see services/appointments.py."""

    __tablename__ = "appointment_requests"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False
    )
    client_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    preferred_time: Mapped[str] = mapped_column(Text, nullable=False)  # the caller's words
    contact: Mapped[str] = mapped_column(Text, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # pending | sending | sent | failed
    email_state: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # The next try. While a worker sends: when its claim ends.
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)  # a code, never a text

    __table_args__ = (
        Index("ux_appointment_requests_event", "session_id", "client_event_id", unique=True),
        Index(
            "ix_appointment_requests_open",
            "next_attempt_at",
            postgresql_where=text("email_state IN ('pending', 'sending')"),
        ),
    )


class CallEvent(Base):
    """One interaction in an open call (chat, pointer, control, server event),
    exported as JSON lines next to the call's recordings.

    ``server_ts`` is when the event happened on the *server* clock (same clock
    family as the recordings): the sender's timestamp shifted by the per-batch
    clock offset, so batching delay and clock skew cancel. ``received_ts`` is
    when the backend got it; ``client_ts`` the sender's raw clock (ms epoch).
    """

    __tablename__ = "call_events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    call_id: Mapped[str] = mapped_column(Text, nullable=False)
    room_sid: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(Text)  # client-generated, for retries
    server_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    received_ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    client_ts: Mapped[int | None] = mapped_column(BigInteger)
    identity: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    __table_args__ = (
        Index("ix_call_events_call_time", "call_id", "room_sid", "server_ts"),
        Index("ux_call_events_event_id", "event_id", unique=True),
    )
