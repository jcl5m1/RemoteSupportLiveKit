"""Pydantic request/response models. Contract: docs/04-api-contract.md."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
)

from .models import AgentMode, ParticipantRole, RecordingKind, RecordingState, UtteranceSource
from .times import AwareMoment

FAILURE_CODE_PATTERN = r"^[A-Za-z0-9_.:-]{1,80}$"

# --- shared ------------------------------------------------------------


class LiveKitCredentials(BaseModel):
    ws_url: str
    token: str
    room_name: str
    identity: str
    expires_at: datetime


# --- session creation --------------------------------------------------


class CreateSessionRequest(BaseModel):
    device_id: str
    # Required (services/names.py): ``400 name_required`` without a usable name.
    display_name: str | None = Field(default=None, max_length=256)
    locale: str = "en-US"
    # Older apps do not send these.
    app_version: str | None = Field(default=None, max_length=64)
    app_platform: str | None = Field(default=None, max_length=32)


class CreateSessionResponse(BaseModel):
    session_id: uuid.UUID
    join_code: str
    join_code_expires_at: datetime
    deep_link: str
    universal_link: str
    qr_payload: str
    caller_session_token: str
    consent_required: bool = True
    consent_text_version: str
    consent_text: str
    # Note: no LiveKit credentials here. See docs/04 and FR-7.1.


class ConsentRequest(BaseModel):
    accepted: bool
    consent_text_version: str


class ConsentResponse(BaseModel):
    accepted: bool
    session_state: str
    livekit: LiveKitCredentials | None = None
    recording_enabled: bool = True


class JoinRequest(BaseModel):
    # Exactly one of join_code / session_id must be set. join_code is the
    # caller-shared 6-char code and works without sign-in; session_id is only
    # for signed-in support operators following a /join/<session_id> link.
    join_code: str | None = None
    session_id: uuid.UUID | None = None
    # Required without sign-in. A signed-in supporter can leave it out: the
    # name of the Google account counts.
    display_name: str | None = Field(default=None, max_length=256)
    # The operator's answer to the recording question. Without it the join is
    # refused with ``consent_required``, whose details hold the text to show.
    consent: ConsentRequest | None = None
    # A random secret of the device. It becomes the ``support_session_token``. If
    # the answer of a join gets lost, the same request gives the same result.
    device_secret: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{32,128}$")


class JoinResponse(BaseModel):
    session_id: uuid.UUID
    livekit: LiveKitCredentials
    ai_enabled: bool
    agent_mode: AgentMode
    recording_enabled: bool
    caller_display_name: str | None = None
    # False: joined without sign-in.
    verified: bool
    # Private to this device: POST /v1/sessions/{id}/support/reconnect. The join
    # code does not work a second time.
    support_session_token: str


class OpenCallJoinRequest(BaseModel):
    # Required (services/names.py): ``400 name_required`` without a usable name.
    display_name: str | None = Field(default=None, max_length=64)
    # Without it the join is refused with ``consent_required``.
    consent: ConsentRequest | None = None


class OpenCallInfo(BaseModel):
    call_id: str
    # recording_enabled: participants may record; recording_active: they are.
    recording_enabled: bool
    recording_active: bool = False
    # Whether the meeting is currently running, and how many are in it.
    room_active: bool = False
    participant_count: int = 0
    # Browser (referrer-restricted) Maps key for "/show" maps in native-app
    # web views, which load with the public base URL as their origin.
    maps_api_key: str | None = None
    maps_map_id: str | None = None
    # Ask this before the join.
    consent_required: bool = True
    consent_text_version: str
    consent_text: str


class CallRecordingFile(BaseModel):
    name: str
    participant: str
    identity: str
    source: str
    started_at: datetime
    size_bytes: int
    content_type: str
    url: str  # short-lived signed GCS URL


class CallEventLogFile(BaseModel):
    name: str
    started_at: datetime
    size_bytes: int
    url: str  # short-lived signed GCS URL (JSON lines)


class CallPhotoFile(BaseModel):
    name: str
    participant: str  # who took it (the phone)
    identity: str
    taken_at: datetime
    size_bytes: int
    content_type: str
    path: str  # stable app path, redirects to a fresh signed URL
    url: str  # short-lived signed GCS URL


class CallRecordingList(BaseModel):
    call_id: str
    recordings: list[CallRecordingFile]
    # Interaction logs (chat, pointer, controls, server events) per room instance.
    event_logs: list[CallEventLogFile] = []
    # Full-resolution photos taken from phone cameras during the call.
    photos: list[CallPhotoFile] = []


class CallEventIn(BaseModel):
    id: str | None = Field(default=None, max_length=64)  # client-generated, dedupes retries
    type: str = Field(max_length=32)
    ts: int | None = None  # sender clock, ms since epoch
    data: dict = Field(default_factory=dict)


class CallEventBatch(BaseModel):
    events: list[CallEventIn] = Field(max_length=100)
    sent_at: int | None = None  # sender clock when the batch was sent (ms epoch)


class CallRecordingState(BaseModel):
    recording: bool
    started_by: str | None = None


class OpenCallJoinResponse(BaseModel):
    call_id: str
    livekit: LiveKitCredentials
    # True when participants may start/stop per-track recording.
    recording_enabled: bool = False


class TranslationJoinRequest(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    # Without it the join is refused with ``consent_required``.
    consent: ConsentRequest | None = None


class TranslationJoinResponse(BaseModel):
    call_id: str
    livekit: LiveKitCredentials


class PublicConfig(BaseModel):
    """Firebase web config for browser Google sign-in (not secret)."""

    firebase_api_key: str | None
    firebase_auth_domain: str
    firebase_project_id: str
    # False: too many wrong join codes, so supporters must sign in for now.
    join_without_sign_in: bool


# --- session detail ----------------------------------------------------


class ParticipantInfo(BaseModel):
    role: ParticipantRole
    identity: str
    display_name: str | None = None
    # Supporter: False without sign-in. None for the caller and the agent.
    verified: bool | None = None
    joined_at: datetime | None = None
    left_at: datetime | None = None


class RecordingInfo(BaseModel):
    kind: RecordingKind
    role: ParticipantRole | None = None
    state: RecordingState
    # Consent text the recorded people accepted; training use needs v2.0 or later.
    consent_text_version: str | None = None
    mime_type: str | None = None
    duration_ms: int | None = None
    size_bytes: int | None = None
    gcs_uri: str | None = None
    download_url: str | None = None
    url_expires_at: datetime | None = None


class SessionDetail(BaseModel):
    session_id: uuid.UUID
    state: str
    room_name: str
    caller_identity: str | None = None
    support_identity: str | None = None
    ai_enabled: bool
    agent_mode: AgentMode
    recording_enabled: bool
    # Recording is on and the caller's consent is stored.
    recording_allowed: bool = False
    metadata_version: int
    # The last alert to supporters, while nobody joined (#2666).
    support_alerted_at: datetime | None = None
    participants: list[ParticipantInfo]
    recordings: list[RecordingInfo]
    started_at: datetime | None = None
    ended_at: datetime | None = None


# --- agent control -----------------------------------------------------


class AgentToggleRequest(BaseModel):
    enabled: bool
    reason: str | None = None


class AgentToggleResponse(BaseModel):
    ai_enabled: bool
    metadata_version: int
    applied_at: datetime


class AgentHeartbeatRequest(BaseModel):
    identity: str = Field(max_length=128)


class AgentHeartbeatResponse(BaseModel):
    active: bool  # false: another agent is in the call now
    silenced: bool  # the supporter lost the right to speak since the last heartbeat


class AgentModeRequest(BaseModel):
    mode: AgentMode


# --- transcripts -------------------------------------------------------


class UtteranceIn(BaseModel):
    client_utterance_id: str
    role: ParticipantRole
    identity: str
    source: UtteranceSource
    start_ms: int
    end_ms: int | None = None
    text: str
    language: str | None = None
    confidence: float | None = None
    agent_mode: AgentMode | None = None
    ai_enabled: bool | None = None


class UtteranceIngestRequest(BaseModel):
    utterances: list[UtteranceIn] = Field(max_length=200)


class UtteranceIngestResponse(BaseModel):
    accepted: int
    duplicates: int


class UtteranceOut(UtteranceIn):
    seq: int


class TranscriptPage(BaseModel):
    utterances: list[UtteranceOut]
    next_cursor: str | None = None


class TranscriptExportUrls(BaseModel):
    jsonl_url: str
    vtt_url: str
    txt_url: str


class RecordingsResponse(BaseModel):
    recordings: list[RecordingInfo]
    transcript: TranscriptExportUrls | None = None


# --- failure log (#2616) ------------------------------------------------


class FailureDetail(BaseModel):
    """Codes and numbers only. A free-text field could carry private speech,
    so there is none, and unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")

    code: str | None = Field(default=None, pattern=FAILURE_CODE_PATTERN)
    component: str | None = Field(default=None, pattern=FAILURE_CODE_PATTERN)
    kind: str | None = Field(default=None, pattern=FAILURE_CODE_PATTERN)
    role: ParticipantRole | None = None
    elapsed_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    limit_ms: int | None = Field(default=None, ge=0, le=86_400_000)


class AgentFailureIn(BaseModel):
    client_failure_id: str = Field(pattern=FAILURE_CODE_PATTERN)
    type: Literal["agent_error", "agent_no_answer", "agent_slow_answer", "recording_failed"]
    occurred_at: datetime
    detail: FailureDetail = Field(default_factory=FailureDetail)


class AgentFailureRequest(BaseModel):
    failures: list[AgentFailureIn] = Field(max_length=50)


class AgentFailureResponse(BaseModel):
    accepted: int


class FailureOut(BaseModel):
    type: str
    source: str
    occurred_at: datetime
    detail: FailureDetail
    # Position in the session, from sessions.started_at (the transcript clock).
    session_offset_ms: int | None = None
    # Position in the recording that contains the failure, if there is one.
    recording_id: int | None = None
    recording_offset_ms: int | None = None


class FailedSession(BaseModel):
    session_id: uuid.UUID
    session_type: Literal["human", "ai_only", "not_joined"]
    created_at: datetime
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    failure_count: int
    counts: dict[str, int]
    last_failure_at: datetime | None = None  # None: only feedback (#2617)
    app_version: str | None = None
    app_platform: str | None = None


class FailedSessionPage(BaseModel):
    sessions: list[FailedSession]
    next_before: datetime | None = None


class FailureRecording(BaseModel):
    id: int
    kind: RecordingKind
    role: ParticipantRole | None = None
    state: RecordingState
    started_at: datetime | None = None
    duration_ms: int | None = None
    mime_type: str | None = None
    download_url: str | None = None
    own: bool = False  # saved by our recorder, not by LiveKit egress


class RecorderRoom(BaseModel):
    session_id: uuid.UUID
    ok: list[str] = Field(max_length=20)  # identities whose media is on disk


class RecorderSyncRequest(BaseModel):
    rooms: list[RecorderRoom] = Field(max_length=1000)
    disk_ok: bool = True
    spool_mb: int = 0
    free_mb: int = 0


class RecorderPerson(BaseModel):
    identity: str
    role: ParticipantRole


class RecorderSession(BaseModel):
    session_id: uuid.UUID
    room_name: str
    url: str
    token: str  # empty if the recorder is in the room
    people: list[RecorderPerson]


class RecorderSyncResponse(BaseModel):
    mode: Literal["cloud", "both", "own"]
    sessions: list[RecorderSession]


class RecorderFileResponse(BaseModel):
    file_id: str
    created: bool


class AgentVoiceResponse(BaseModel):
    recording_id: str
    created: bool


class FailureUtterance(BaseModel):
    start_ms: int
    role: ParticipantRole
    text: str


class FeedbackOut(BaseModel):
    """What a caller said after the word "feedback" (#2617)."""

    comment: str
    status: str
    occurred_at: datetime
    last_question: str | None = None
    last_answer: str | None = None
    consent_text_version: str | None = None
    training_allowed: bool
    session_offset_ms: int
    recording_id: int | None = None
    recording_offset_ms: int | None = None


class FailedSessionDetail(BaseModel):
    session: FailedSession
    failures: list[FailureOut]
    feedback: list[FeedbackOut]
    recordings: list[FailureRecording]
    transcript: list[FailureUtterance]


# --- a caller asks for a person (#2666) --------------------------------


class SupportRequestResult(BaseModel):
    """What is true now. The caller hears exactly this.

    ``alerted``: an alert went to ``people`` supporters now. ``waiting``: the last
    alert is not old enough for a new one. ``nobody_on_duty``: no alert.
    ``not_reached``: supporters are on duty, but no alert could be sent.
    ``sending``: another request sends the alert at this moment. ``unknown``: a push
    service did not answer in time, so the alert can have gone out or not.
    ``limit``: too many alerts, so no new one. ``joined``: a supporter used the
    one place in this call.
    """

    state: Literal[
        "alerted",
        "waiting",
        "nobody_on_duty",
        "not_reached",
        "sending",
        "unknown",
        "limit",
        "joined",
    ]
    people: int = 0
    # Until the caller hears that nobody answered.
    answer_seconds: int


class WaitingCaller(BaseModel):
    session_id: uuid.UUID
    caller_name: str | None = None
    requested_at: datetime
    alerted_at: datetime | None = None
    alerts: int


class WaitingList(BaseModel):
    on_duty: bool
    # For the browser's push subscription. None: this server sends no web push.
    push_public_key: str | None = None
    waiting: list[WaitingCaller]


class DutyIn(BaseModel):
    # None: no change, only store this browser.
    on_duty: bool | None = None
    # This browser at its push service; None if it has no push.
    push_endpoint: str | None = Field(default=None, max_length=2000)


class DutyOut(BaseModel):
    on_duty: bool


class PushTestResult(BaseModel):
    """Browsers of this supporter for which the push service took the alert."""

    sent: int


# --- spoken feedback (#2617) ------------------------------------------


class FeedbackIn(BaseModel):
    comment: str = Field(min_length=1, max_length=8000)
    status: Literal["complete", "partial"] = "complete"
    start_ms: int
    end_ms: int | None = None
    occurred_at: AwareDatetime
    last_question: str | None = Field(default=None, max_length=4000)
    last_answer: str | None = Field(default=None, max_length=4000)
    agent_mode: AgentMode | None = None
    ai_enabled: bool | None = None


class FeedbackSaved(BaseModel):
    client_feedback_id: str
    training_allowed: bool


class FeedbackListItem(BaseModel):
    session_id: uuid.UUID
    occurred_at: datetime
    comment: str
    status: str
    app_version: str | None = None
    app_platform: str | None = None
    training_allowed: bool


class FeedbackPage(BaseModel):
    feedback: list[FeedbackListItem]
    next_before: datetime | None = None


def _no_zero(text: object) -> object:
    """Postgres has no text with a zero character. Without it, the record is still good."""
    return text.replace("\x00", "") if isinstance(text, str) else text


NoZero = BeforeValidator(_no_zero)
LongText = Annotated[str, Field(max_length=20_000), NoZero]


class ResponsibilityIn(BaseModel):
    """What the caller said to the question about the risk (#2906)."""

    client_event_id: str = Field(pattern=r"^[0-9A-Za-z-]{8,64}$")
    accepted: bool
    text_version: str = Field(pattern=r"^[0-9A-Za-z._-]{1,40}$")
    asked: LongText  # the text that the agent said
    question: LongText  # the risky question of the caller
    words: LongText  # the exact words of the caller
    occurred_at: AwareMoment


class ResponsibilitySaved(BaseModel):
    client_event_id: str
    duplicate: bool


class ResponsibilityOut(BaseModel):
    accepted: bool
    text_version: str
    question: str
    words: str
    occurred_at: datetime  # clock of the agent
    received_at: datetime  # clock of the server


def _words(shortest: int, longest: int) -> StringConstraints:
    return StringConstraints(strip_whitespace=True, min_length=shortest, max_length=longest)


class AppointmentIn(BaseModel):
    """No person is available now: the caller wants one at another time (#2909)."""

    client_event_id: str = Field(pattern=r"^[0-9A-Za-z-]{8,64}$")
    preferred_time: Annotated[str, _words(1, 500), NoZero]  # the caller's own words
    contact: Annotated[str, _words(1, 200), NoZero]  # phone or email, as the caller confirmed it
    question: Annotated[str, _words(0, 2000), NoZero]  # what they need help with
    occurred_at: AwareMoment


class AppointmentSaved(BaseModel):
    """In the database. This does not say that the email is out."""

    client_event_id: str
    state: Literal["stored"] = "stored"
    duplicate: bool


class AppointmentOut(BaseModel):
    id: int
    session_id: uuid.UUID
    caller_name: str | None = None
    occurred_at: datetime
    preferred_time: str
    contact: str
    question: str
    email_state: Literal["pending", "sent", "failed"]
    email_error: str | None = None  # a code. ``result_unknown``: look in the mailbox
    attempts: int
    sent_at: datetime | None = None


class AppointmentPage(BaseModel):
    appointments: list[AppointmentOut]
    email_on: bool
    next_before_id: int | None = None


class QuestionLine(BaseModel):
    role: Literal["caller", "agent"]
    text: str


class QuestionOut(BaseModel):
    """What a caller asked, and what the AI said before the next caller sentence."""

    id: int
    session_id: uuid.UUID
    asked_at: datetime
    question: str
    answer: str | None = None
    # After a risky question the AI asks for the responsibility. ``answer`` has that
    # text. These are the words after it, up to and with the answer that followed.
    follow_up: list[QuestionLine]
    emergency: bool  # the AI gave the fixed answer to an emergency
    # Only from the stored record, never from the words. no_record: the AI asked, and
    # there is no record.
    risk: Literal["accepted", "not_accepted", "no_record"] | None = None
    responsibility: ResponsibilityOut | None = None
    no_answer: bool
    supporter_spoke: bool  # a support person spoke after the question
    has_call_page: bool  # support-web/failures shows this session with its transcript


class QuestionPage(BaseModel):
    questions: list[QuestionOut]
    next_cursor: str | None = None
