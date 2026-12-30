"""Our own call recorder, backend side (#2635)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from livekit import api
from sqlalchemy import select, text

from app import schemas
from app.config import get_settings
from app.local_storage import LocalStorageClient
from app.models import (
    ConsentEvent,
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFailure,
    SessionParticipant,
    SessionState,
)
from app.routers import webhooks
from app.services import egress, failures, recorder
from app.services.livekit_tokens import room_name_for

settings = get_settings()
SERVICE = {"X-Service-Key": settings.service_api_key}
FILE_ID = "0123456789abcdef" * 2
CALLER = ParticipantRole.CALLER
SUPPORT = ParticipantRole.SUPPORT


class _Egress:
    """Counts the starts. ``fail`` is raised that often first."""

    def __init__(self, fail: list[Exception] | None = None) -> None:
        self.started: list[str] = []
        self.fail = fail or []

    async def start_participant_egress(self, request):
        if self.fail:
            raise self.fail.pop(0)
        self.started.append(request.identity)
        return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")


class _Room:
    """Who is in the room, as LiveKit says."""

    def __init__(self, *people: str) -> None:
        self.people = people

    async def list_participants(self, request):
        if not self.people:
            raise api.ServerError(api.ServerErrorCode.NOT_FOUND, "no room", status=404)
        return api.ListParticipantsResponse(
            participants=[api.ParticipantInfo(identity=i) for i in self.people]
        )


class _Lk:
    def __init__(self, *fail: Exception) -> None:
        self.egress = _Egress(list(fail))
        self.room = _Room("caller-1", "support-1")


@pytest.fixture(autouse=True)
async def _clean(app, tmp_path, monkeypatch):
    app.state.lkapi = _Lk()
    app.state.gcs_client = LocalStorageClient(tmp_path, "http://test", "s")
    recorder.reset()
    monkeypatch.setattr(settings, "recorder_mode", "own")
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0))
    async with recorder.AsyncSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions CASCADE"))
        await db.commit()


async def _session(
    *, consent: bool | None = True, people=(CALLER,), state=SessionState.ACTIVE, **fields
) -> uuid.UUID:
    sid = uuid.uuid4()
    async with recorder.AsyncSessionLocal() as db:
        db.add(
            Session(
                id=sid, room_name=room_name_for(sid), state=state, caller_identity="caller-1",
                support_identity="support-1", **fields,
            )
        )
        await db.flush()
        if consent is not None:
            db.add(ConsentEvent(session_id=sid, accepted=consent, consent_text_version="v2.0"))
        for role in people:
            db.add(
                SessionParticipant(
                    session_id=sid, role=role, identity=f"{role.value}-1",
                    joined_at=datetime.now(UTC),
                )
            )
        await db.commit()
    return sid


async def _get_session(sid: uuid.UUID) -> Session:
    async with recorder.AsyncSessionLocal() as db:
        session = await db.get(Session, sid)
        assert session is not None
        return session


async def _change(sid: uuid.UUID, sql: str) -> None:
    async with recorder.AsyncSessionLocal() as db:
        await db.execute(text(sql), {"s": sid})
        await db.commit()


async def _rows(model, sid: uuid.UUID) -> list:
    async with recorder.AsyncSessionLocal() as db:
        return list((await db.execute(select(model).where(model.session_id == sid))).scalars())


def _sync(*rooms: tuple[uuid.UUID, list[str]], disk_ok=True) -> schemas.RecorderSyncRequest:
    return schemas.RecorderSyncRequest(
        rooms=[schemas.RecorderRoom(session_id=s, ok=ok) for s, ok in rooms], disk_ok=disk_ok
    )


async def _settle() -> None:
    while recorder._fallbacks:
        await asyncio.gather(*recorder._fallbacks.values())
        await asyncio.sleep(0)


# --- plan ---------------------------------------------------------------------


async def test_token_is_hidden_and_cannot_send(client) -> None:
    sid = await _session()
    res = await client.post("/v1/recorder/sync", json={"rooms": []}, headers=SERVICE)
    assert res.status_code == 200
    (entry,) = res.json()["sessions"]
    assert entry["people"] == [{"identity": "caller-1", "role": "caller"}]
    claims = jwt.decode(entry["token"], options={"verify_signature": False})
    video = claims["video"]
    assert video["room"] == room_name_for(sid)
    assert video["hidden"] and video["roomJoin"] and video["canSubscribe"]
    assert not video["canPublish"] and not video["canPublishData"]
    assert not video.get("roomAdmin") and not video.get("roomRecord")

    again = await recorder.sync(_Lk(), _sync((sid, [])))
    assert again.sessions[0].token == ""  # it is in the room


@pytest.mark.parametrize("path", ["public", "no-key"])
async def test_only_the_recorder_may_ask(client, path) -> None:
    headers = {**SERVICE, "X-Forwarded-For": "1.2.3.4"} if path == "public" else {}
    res = await client.post("/v1/recorder/sync", json={"rooms": []}, headers=headers)
    assert res.status_code == (404 if path == "public" else 401)


async def test_who_is_not_in_the_plan() -> None:
    await _session(consent=None)
    await _session(consent=False)
    await _session(recording_enabled=False)
    await _session(state=SessionState.COMPLETED)
    await _session(people=())
    gone = await _session()
    await _change(gone, "UPDATE session_participants SET left_at = now() WHERE session_id = :s")
    assert await recorder.plan() == []


async def _answer(sid: uuid.UUID, role: str, accepted: bool, version="v2.0") -> None:
    async with recorder.AsyncSessionLocal() as db:
        db.add(
            ConsentEvent(
                session_id=sid, role=role, accepted=accepted, consent_text_version=version
            )
        )
        await db.commit()


async def test_consent_counts_for_one_person_only(client) -> None:
    sid = await _session(people=(CALLER, SUPPORT))
    assert {p.role for p in await recorder.plan()} == {CALLER}
    assert (await _put(client, sid, role="support")).status_code == 409
    await _answer(sid, "support", True)
    assert {p.role for p in await recorder.plan()} == {CALLER, SUPPORT}
    await _answer(sid, "caller", False)  # the last answer counts
    assert {p.role for p in await recorder.plan()} == {SUPPORT}
    await _answer(sid, "caller", True, "v1.0")  # the old text is not enough
    assert {p.role for p in await recorder.plan()} == {SUPPORT}


async def test_mode_cloud_plans_nothing(monkeypatch) -> None:
    await _session()
    monkeypatch.setattr(settings, "recorder_mode", "cloud")
    answer = await recorder.sync(_Lk(), _sync())
    assert answer.mode == "cloud" and answer.sessions == []


# --- egress and fallback ------------------------------------------------------


@pytest.mark.parametrize(("mode", "started"), [("own", []), ("both", ["caller-1"])])
async def test_the_webhook_starts_egress_only_in_the_other_modes(
    monkeypatch, mode, started
) -> None:
    monkeypatch.setattr(settings, "recorder_mode", mode)
    session, lk = await _get_session(await _session()), _Lk()
    request = type("R", (), {"app": type("A", (), {"state": type("S", (), {"lkapi": lk})})})
    await webhooks._ensure_participant_egress(request, session, CALLER, "caller-1")
    assert lk.egress.started == started


async def test_no_fallback_while_the_recorder_confirms() -> None:
    sid, lk = await _session(), _Lk()
    now = asyncio.get_running_loop().time()
    await recorder.watch_once(lk, now)
    await recorder.sync(_Lk(), _sync((sid, ["caller-1"])))
    await recorder.watch_once(lk)
    assert lk.egress.started == [] and await _rows(SessionFailure, sid) == []


@pytest.mark.parametrize("seen", [False, True])
async def test_fallback_starts_one_egress(seen) -> None:
    sid, lk = await _session(), _Lk()
    if seen:
        await recorder.sync(_Lk(), _sync((sid, ["caller-1"])))
    import time

    start = time.monotonic()
    await recorder.watch_once(lk, start)
    assert lk.egress.started == []
    if seen:
        recorder._confirmed[(sid, CALLER)] = start - 1000
    await recorder.watch_once(lk, start + 60)
    await _settle()
    await recorder.watch_once(lk, start + 61)
    await _settle()
    assert lk.egress.started == ["caller-1"]
    (row,) = await _rows(Recording, sid)
    assert row.state == RecordingState.STARTING and row.egress_id.startswith("EG_")
    (failure,) = await _rows(SessionFailure, sid)
    assert failure.failure_type == failures.RECORDER_FAILED
    assert failure.detail["code"] == ("stopped" if seen else "no_confirmation")
    # LiveKit records this person now, so our recorder must stop.
    assert (await recorder.sync(_Lk(), _sync((sid, [])))).sessions == []


async def test_fallback_retries_the_limit_and_logs_a_refusal() -> None:
    limit = api.ServerError(api.ServerErrorCode.RESOURCE_EXHAUSTED, "limit", status=429)
    sid, lk = await _session(), _Lk(limit)
    await recorder.watch_once(lk, 0)
    await recorder.watch_once(lk, 60)
    await _settle()
    assert lk.egress.started == ["caller-1"]

    recorder.reset()
    sid, lk = await _session(), _Lk(*[limit] * 9)
    await _change(sid, "DELETE FROM sessions WHERE id <> :s")
    await recorder.watch_once(lk, 0)
    await recorder.watch_once(lk, 60)
    await _settle()
    assert {f.failure_type for f in await _rows(SessionFailure, sid)} == {
        failures.RECORDER_FAILED, failures.RECORDING_REFUSED,
    }


async def test_fallback_stops_if_the_recorder_is_back() -> None:
    sid, lk = await _session(), _Lk()
    (person,) = await recorder.plan()
    await recorder.sync(_Lk(), _sync((sid, ["caller-1"])))
    await recorder._fall_back(lk, person)
    assert lk.egress.started == []


@pytest.mark.parametrize("people", [(), ("support-1",)])
async def test_a_person_who_left_without_a_webhook(people) -> None:
    sid, lk = await _session(), _Lk()
    lk.room.people = people
    assert (await recorder.sync(lk, _sync())).sessions == []
    await recorder.watch_once(lk, 0)
    await recorder.watch_once(lk, 60)
    await _settle()
    assert lk.egress.started == [] and await _rows(SessionFailure, sid) == []


async def test_both_mode_logs_and_starts_no_second_egress(monkeypatch) -> None:
    monkeypatch.setattr(settings, "recorder_mode", "both")
    sid, lk = await _session(), _Lk()
    await recorder.sync(_Lk(), _sync(disk_ok=False))
    await recorder.watch_once(lk, 0)
    await recorder.watch_once(lk, 60)
    await _settle()
    assert lk.egress.started == []
    (failure,) = await _rows(SessionFailure, sid)
    assert failure.detail["code"] == "disk_full"


# --- files --------------------------------------------------------------------


async def _put(client, sid, *, data=b"video", file_id=FILE_ID, mime="video/mp4", **params):
    query = {
        "role": "caller", "started_at": "2026-12-30T06:00:00.250Z", "duration_ms": 5000, **params,
    }
    return await client.put(
        f"/v1/recorder/sessions/{sid}/files/{file_id}", params=query, content=data,
        headers={**SERVICE, "Content-Type": mime},
    )


async def test_file_is_stored_once(client, app, tmp_path) -> None:
    sid = await _session(state=SessionState.COMPLETED)
    await failures.record(
        sid, failures.RECORDING_MISSING, failures.missing_key(RecordingKind.PARTICIPANT, CALLER)
    )
    for created in (True, False):
        res = await _put(client, sid)
        assert res.status_code == 200 and res.json()["created"] is created
    (row,) = await _rows(Recording, sid)
    assert (row.kind, row.role, row.state) == (
        RecordingKind.PARTICIPANT, CALLER, RecordingState.COMPLETE,
    )
    assert row.started_at == datetime(2026, 12, 30, 6, 0, 0, 250_000, UTC)
    assert row.ended_at - row.started_at == timedelta(seconds=5)
    assert row.consent_text_version == "v2.0"
    name = row.gcs_uri.removeprefix(f"gs://{settings.gcs_bucket}/")
    assert name.startswith(f"sessions/{sid}/media/caller-participant-own-20261230T060000Z-")
    blob = app.state.gcs_client.bucket(settings.gcs_bucket).blob(name)
    assert blob.download_as_bytes() == b"video" and row.size_bytes == 5
    assert await _rows(SessionFailure, sid) == []


@pytest.mark.parametrize(
    ("session", "put", "status"),
    [
        ({"state": SessionState.PURGED}, {}, 410),
        ({"consent": False}, {}, 409),
        ({"recording_enabled": False}, {}, 409),
        ({}, {"data": b""}, 422),
        ({}, {"mime": "text/html"}, 422),
        ({}, {"data": b"x" * 50}, 413),
    ],
)
async def test_refused_files_leave_nothing(client, tmp_path, monkeypatch, session, put, status):
    monkeypatch.setattr(settings, "recorder_max_file_bytes", 20)
    sid = await _session(**session)
    assert (await _put(client, sid, **put)).status_code == status
    assert await _rows(Recording, sid) == []
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []


async def test_purge_during_the_upload_wins(app, tmp_path) -> None:
    sid = await _session()

    async def body():
        yield b"first"
        await _change(sid, "UPDATE sessions SET state = 'purged' WHERE id = :s")
        yield b"second"

    with pytest.raises(recorder.Refused) as error:
        await recorder.store_file(
            app.state.gcs_client, sid, FILE_ID, body(), role=CALLER, mime_type="video/webm",
            started_at=datetime.now(UTC), duration_ms=1,
        )
    assert error.value.status_code == 410
    assert [p for p in tmp_path.rglob("*") if p.is_file()] == []
