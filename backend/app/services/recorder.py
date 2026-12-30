"""Backend side of our own call recorder (#2635, docs/06-recording-transcripts.md).

The recorder (``recorder/``) asks once per second whom it must record
(``sync``). It joins the rooms as a hidden, subscribe-only participant, saves
the encoded media and sends the files after the call (``store_file``).

``RECORDER_MODE``:

* ``cloud``: LiveKit egress records, as before. The recorder does nothing.
* ``both``: both record. This is for the comparison of the two.
* ``own``: the recorder records. LiveKit egress starts for a person only if the
  recorder does not confirm this person in time (``watch_once``).

A person is recorded only while in the room, and only with a stored "yes" to
the recording. The state here is in memory: the recorder repeats it every
second, so a restart of the backend loses nothing.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial

from google.api_core.exceptions import NotFound
from google.cloud import storage as gcs
from livekit import api
from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import schemas
from ..config import get_settings
from ..db import AsyncSessionLocal
from ..models import (
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionParticipant,
    SessionState,
)
from . import consent, egress, failures, storage

logger = logging.getLogger(__name__)
settings = get_settings()

EGRESS_ID_PREFIX = "own:"
EXTENSIONS = {"video/mp4": "mp4", "video/webm": "webm", "audio/webm": "webm"}
_CHUNK = 8 * 1024 * 1024
FALLBACK_COOLDOWN_SECONDS = 30.0
ABSENT_SECONDS = 5.0  # the next question to LiveKit about a person who is gone

Key = tuple[uuid.UUID, ParticipantRole]


@dataclass(frozen=True)
class Person:
    session_id: uuid.UUID
    room_name: str
    identity: str
    role: ParticipantRole
    joined_at: datetime | None

    @property
    def key(self) -> Key:
        return self.session_id, self.role


class Refused(Exception):
    """The file must not be stored, now or later."""

    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


_first_seen: dict[Key, float] = {}
_confirmed: dict[Key, float] = {}
_fallbacks: dict[Key, asyncio.Task[None]] = {}
_cooldown: dict[Key, float] = {}
_absent: dict[Key, float] = {}
_disk_full = False


def reset() -> None:
    """Forget everything (tests)."""
    global _disk_full
    _disk_full = False
    for state in (_first_seen, _confirmed, _fallbacks, _cooldown, _absent):
        state.clear()


# --- who may be recorded ------------------------------------------------------


async def consent_version(
    db: AsyncSession, session_id: uuid.UUID, role: ParticipantRole
) -> str | None:
    """The consent text that this person accepted; None if we must not record.

    Older texts than v2.0 do not count: they do not say what the files are for.
    """
    version = await consent.session_version(db, session_id, role.value)
    return version if version in consent.TRAINING_CONSENT_VERSIONS else None


async def plan() -> list[Person]:
    """The people that the recorder must record now."""
    if settings.recorder_mode == "cloud":
        return []
    async with AsyncSessionLocal() as db:
        query = (
            select(Session, SessionParticipant)
            .join(SessionParticipant, SessionParticipant.session_id == Session.id)
            .where(
                Session.state == SessionState.ACTIVE,
                Session.recording_enabled.is_(True),
                SessionParticipant.role.in_(egress.HUMAN_ROLES),
                SessionParticipant.joined_at.is_not(None),
                SessionParticipant.left_at.is_(None),
            )
        )
        if settings.recorder_mode == "own":
            # LiveKit took over: one file per person, not two.
            query = query.where(
                ~exists().where(
                    Recording.session_id == Session.id,
                    Recording.kind == RecordingKind.PARTICIPANT,
                    Recording.role == SessionParticipant.role,
                    Recording.state.in_((RecordingState.STARTING, RecordingState.ACTIVE)),
                )
            )
        return [
            Person(session.id, session.room_name, p.identity, p.role, p.joined_at)
            for session, p in (await db.execute(query)).all()
            if await consent_version(db, session.id, p.role)
        ]


async def _present(lkapi: api.LiveKitAPI, person: Person) -> bool:
    """LiveKit says that this person is in the room.

    The rows can be wrong: LiveKit drops a ``participant_left`` webhook that
    waited too long. A recorder that trusts them joins an empty room again and
    again. No answer counts as "present": better one join too many.
    """
    now = time.monotonic()
    if now < _absent.get(person.key, 0.0):
        return False
    try:
        resp = await lkapi.room.list_participants(
            api.ListParticipantsRequest(room=person.room_name)
        )
        found = any(p.identity == person.identity for p in resp.participants)
    except api.ServerError as exc:
        if exc.code != api.ServerErrorCode.NOT_FOUND:
            return True
        found = False
    except Exception:  # noqa: BLE001
        return True
    if not found:
        _absent[person.key] = now + ABSENT_SECONDS
    return found


# --- the recorder asks --------------------------------------------------------


def _token(person: Person) -> str:
    """Hidden, and it cannot send. The fixed identity makes LiveKit remove an
    older recorder of the same room. ``recorder`` tells the server not to keep
    a room open for it."""
    grants = api.VideoGrants(
        room_join=True,
        room=person.room_name,
        hidden=True,
        recorder=True,
        can_subscribe=True,
        can_publish=False,
        can_publish_data=False,
        can_update_own_metadata=False,
    )
    return (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(f"recorder-{person.session_id}")
        .with_grants(grants)
        .with_ttl(timedelta(seconds=60))
        .to_jwt()
    )


async def sync(
    lkapi: api.LiveKitAPI, body: schemas.RecorderSyncRequest
) -> schemas.RecorderSyncResponse:
    global _disk_full
    if not body.disk_ok and not _disk_full:
        logger.error(
            "recorder disk limit: spool %d MB, free %d MB", body.spool_mb, body.free_mb
        )
    _disk_full = not body.disk_ok

    now = time.monotonic()
    people = await plan()
    joined = {room.session_id: set(room.ok) for room in body.rooms}
    sessions: dict[uuid.UUID, schemas.RecorderSession] = {}
    for p in people:
        if p.identity in joined.get(p.session_id, ()):
            _confirmed[p.key] = now
        if p.session_id not in joined and not await _present(lkapi, p):
            continue
        entry = sessions.get(p.session_id)
        if entry is None:
            entry = sessions[p.session_id] = schemas.RecorderSession(
                session_id=p.session_id,
                room_name=p.room_name,
                url=settings.livekit_url,
                token="" if p.session_id in joined else _token(p),
                people=[],
            )
        entry.people.append(schemas.RecorderPerson(identity=p.identity, role=p.role))
    return schemas.RecorderSyncResponse(
        mode=settings.recorder_mode, sessions=list(sessions.values())
    )


# --- fallback -----------------------------------------------------------------


def _is_safe(key: Key, now: float) -> bool:
    last = _confirmed.get(key)
    return last is not None and now - last <= settings.recorder_silence_seconds


async def watch_once(lkapi: api.LiveKitAPI, now: float | None = None) -> None:
    """Find people that the recorder should record and does not."""
    now = time.monotonic() if now is None else now
    people = await plan()
    keys = {p.key for p in people}
    for state in (_first_seen, _confirmed, _cooldown, _absent):
        for key in [k for k in state if k not in keys]:
            del state[key]

    for p in people:
        first = _first_seen.setdefault(p.key, now)
        if _is_safe(p.key, now):
            continue
        seen = _confirmed.get(p.key)
        if seen is None and now - first <= settings.recorder_confirm_seconds:
            continue
        if not await _present(lkapi, p):
            _first_seen.pop(p.key, None)  # a person who comes back gets the full time
            _confirmed.pop(p.key, None)
            continue
        code = "disk_full" if _disk_full else "stopped" if seen else "no_confirmation"
        joined = int(p.joined_at.timestamp()) if p.joined_at else 0
        await failures.record(
            p.session_id,
            failures.RECORDER_FAILED,
            f"{failures.RECORDER_FAILED}:{p.role.value}:{joined}:{code}",
            detail=schemas.FailureDetail(
                kind=RecordingKind.PARTICIPANT.value, role=p.role, component="recorder", code=code
            ),
        )
        if settings.recorder_mode != "own":
            continue
        if p.key in _fallbacks or now < _cooldown.get(p.key, 0.0):
            continue
        logger.warning("recorder: LiveKit takes over %s/%s (%s)", p.role.value, p.session_id, code)
        task = asyncio.create_task(_fall_back(lkapi, p))
        _fallbacks[p.key] = task
        task.add_done_callback(partial(_fallback_done, p.key))


def _fallback_done(key: Key, _task: asyncio.Task[None]) -> None:
    _fallbacks.pop(key, None)
    _cooldown[key] = time.monotonic() + FALLBACK_COOLDOWN_SECONDS


async def _fall_back(lkapi: api.LiveKitAPI, person: Person) -> None:
    """Start the egress. Stops if the recorder is back or the person is gone."""
    last: BaseException | None = None
    for delay in (0.0, *egress.START_RETRY_DELAYS):
        await asyncio.sleep(delay)
        try:
            if _is_safe(person.key, time.monotonic()):
                return
            if person.key not in {p.key for p in await plan()}:
                return
            async with AsyncSessionLocal() as db:
                session = await db.get(Session, person.session_id)
            if session is not None:
                await egress.start_participant_egress(lkapi, session, person.role, person.identity)
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            if not egress.is_concurrency_limit(exc):
                logger.exception("recorder: the fallback egress failed")
                break
    if last is not None:
        await failures.recording_refused(
            person.session_id, RecordingKind.PARTICIPANT, person.role, last
        )


async def watch(lkapi: api.LiveKitAPI, interval: float = 1.0) -> None:
    """Background task of the backend. Never ends by itself."""
    if settings.recorder_mode == "cloud":
        return
    while True:
        await asyncio.sleep(interval)
        try:
            await watch_once(lkapi)
        except Exception:  # noqa: BLE001 -- the next round tries again
            logger.exception("recorder watch failed")


# --- files --------------------------------------------------------------------


async def _allowed(db: AsyncSession, session_id: uuid.UUID, role: ParticipantRole) -> str:
    """The consent text version of this person. Raises if the file must not be
    stored. Locks the session, like the purge does, so that no file arrives in
    the middle of a purge."""
    session = await db.get(Session, session_id, with_for_update=True, populate_existing=True)
    if session is None or session.state == SessionState.PURGED:
        raise Refused(410, "session_gone")
    version = await consent_version(db, session_id, role)
    if not session.recording_enabled or version is None:
        raise Refused(409, "recording_not_allowed")
    return version


async def store_file(
    client: gcs.Client,
    session_id: uuid.UUID,
    file_id: str,
    body: AsyncIterator[bytes],
    *,
    role: ParticipantRole,
    mime_type: str,
    started_at: datetime,
    duration_ms: int,
) -> bool:
    """Stream one file to the storage and add its row. False: it was there."""
    egress_id = f"{EGRESS_ID_PREFIX}{file_id}"
    async with AsyncSessionLocal() as db:
        await _allowed(db, session_id, role)
        if await db.scalar(select(exists().where(Recording.egress_id == egress_id))):
            return False
    stamp = started_at.strftime("%Y%m%dT%H%M%SZ")
    path = (
        f"sessions/{session_id}/media/"
        f"{role.value}-participant-own-{stamp}-{file_id[:12]}.{EXTENSIONS[mime_type]}"
    )
    blob = client.bucket(settings.gcs_bucket).blob(path)
    # The upload can take minutes, so the session is not locked during it.
    try:
        size = await _upload(blob, body, mime_type)
        async with AsyncSessionLocal() as db:
            version = await _allowed(db, session_id, role)
            created = await db.execute(
                insert(Recording)
                .values(
                    session_id=session_id,
                    egress_id=egress_id,
                    kind=RecordingKind.PARTICIPANT,
                    role=role,
                    state=RecordingState.COMPLETE,
                    gcs_uri=storage.gcs_uri(path),
                    mime_type=mime_type,
                    duration_ms=duration_ms,
                    size_bytes=size,
                    consent_text_version=version,
                    started_at=started_at,
                    ended_at=started_at + timedelta(milliseconds=duration_ms),
                )
                .on_conflict_do_nothing(index_elements=[Recording.egress_id])
                .returning(Recording.id)
            )
            new = created.scalar_one_or_none() is not None
            await db.commit()
    except Refused:
        await _discard(blob)
        raise
    # The end of the session came before the file.
    await failures.clear(
        session_id, failures.missing_key(RecordingKind.PARTICIPANT, role)
    )
    return new


async def _discard(blob: gcs.Blob) -> None:
    try:
        await asyncio.to_thread(blob.delete)
    except NotFound:
        pass  # refused before the upload ended, or the purge was faster


async def _upload(blob: gcs.Blob, body: AsyncIterator[bytes], mime_type: str) -> int:
    size = 0
    buffer = bytearray()
    writer = await asyncio.to_thread(
        blob.open, "wb", chunk_size=_CHUNK, content_type=mime_type
    )
    try:
        async for chunk in body:
            buffer += chunk
            size += len(chunk)
            if size > settings.recorder_max_file_bytes:
                raise Refused(413, "file_too_large")
            if len(buffer) >= _CHUNK:
                await asyncio.to_thread(writer.write, bytes(buffer))
                buffer.clear()
        if not size:
            raise Refused(422, "bad_file")
        await asyncio.to_thread(writer.write, bytes(buffer))
        await asyncio.to_thread(writer.close)
    except BaseException:
        # close() would make the incomplete object visible.
        await asyncio.to_thread(writer.terminate)
        raise
    return size


def started_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
