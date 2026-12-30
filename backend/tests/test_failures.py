"""Failure log (#2616): what is logged, idempotence, privacy, sweeper, admin API."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from livekit import api
from sqlalchemy import select, text

from app.config import get_settings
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
    TranscriptUtterance,
    UtteranceSource,
)
from app.services import egress, failures, idle_sweeper
from app.services.livekit_tokens import role_from_identity, room_name_for

from .conftest import recordings_started

NOW = datetime.now(UTC)
SERVICE = {"X-Service-Key": get_settings().service_api_key}
AGENT_ID = "agent-AJ_u3kFjLPVhJ"  # the SDK's form: "agent-" + job id


@pytest.fixture(autouse=True)
async def _clean(app):
    async with failures.AsyncSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions CASCADE"))
        await db.commit()


async def _session(people: dict[str, tuple[float, float | None]] | None = None, **fields):
    """``people``: role -> (joined, left) in seconds before now."""
    sid = uuid.uuid4()
    fields.setdefault("state", SessionState.ACTIVE)
    fields.setdefault("caller_identity", "caller-1")
    fields.setdefault("support_identity", "support-1")
    async with failures.AsyncSessionLocal() as db:
        db.add(Session(id=sid, room_name=room_name_for(sid), **fields))
        await db.flush()
        for role in ("caller", "support"):
            db.add(
                ConsentEvent(
                    session_id=sid, role=role, accepted=True, consent_text_version="v2.0"
                )
            )
        for role, (joined, left) in (people or {}).items():
            db.add(
                SessionParticipant(
                    session_id=sid,
                    role=ParticipantRole(role),
                    identity=f"{role}-1",
                    joined_at=NOW - timedelta(seconds=joined),
                    left_at=None if left is None else NOW - timedelta(seconds=left),
                )
            )
        await db.commit()
    return sid


async def _rows(sid) -> list[SessionFailure]:
    async with failures.AsyncSessionLocal() as db:
        q = select(SessionFailure).where(SessionFailure.session_id == sid).order_by(
            SessionFailure.id
        )
        return list((await db.execute(q)).scalars())


async def _types(sid) -> list[str]:
    return sorted(r.failure_type for r in await _rows(sid))


def _request(app):
    return type("Req", (), {"app": app})()


def _event(name, sid, identity, **participant):
    return api.WebhookEvent(
        event=name,
        room=api.Room(name=room_name_for(sid)),
        participant=api.ParticipantInfo(identity=identity, sid="PA_1", **participant),
    )


# --- the log ----------------------------------------------------------------


async def test_record_is_idempotent_and_capped(app, monkeypatch) -> None:
    sid = await _session()
    assert await failures.record(sid, "unclean_end", "k1") is True
    assert await failures.record(sid, "unclean_end", "k1") is False
    monkeypatch.setattr(failures.settings, "failure_max_per_session", 2)
    assert await failures.record(sid, "unclean_end", "k2") is True
    assert await failures.record(sid, "unclean_end", "k3") is False
    assert len(await _rows(sid)) == 2


async def test_record_never_raises(app, monkeypatch) -> None:
    # Unknown session: the foreign key fails.
    assert await failures.record(uuid.uuid4(), "unclean_end", "k") is False

    def broken():
        raise RuntimeError("database down")

    monkeypatch.setattr(failures, "AsyncSessionLocal", broken)
    assert await failures.record(uuid.uuid4(), "unclean_end", "k") is False
    await failures.clear(uuid.uuid4(), "k")
    await failures.check_finished_session(uuid.uuid4())


def test_error_code_has_no_message() -> None:
    exc = api.ServerError(code="resource_exhausted", msg="private words", status=429)
    assert failures.error_code(exc) == "ServerError:resource_exhausted"
    assert failures.error_code(ValueError("private words")) == "ValueError"


# --- agent identity ---------------------------------------------------------


async def test_agent_join_is_saved_and_is_not_a_human(app) -> None:
    from app.routers.webhooks import _handle_participant_joined, _handle_track_published

    calls: list[str] = []

    class Egress:
        async def start_participant_egress(self, request):
            calls.append(request.identity)
            return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")

        async def start_room_composite_egress(self, request):
            calls.append("composite")
            return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")

    app.state.lkapi.egress = Egress()
    assert role_from_identity(AGENT_ID) == ParticipantRole.AGENT
    sid = await _session()
    for identity in (AGENT_ID, "caller-1"):
        await _handle_participant_joined(
            _request(app), _event("participant_joined", sid, identity)
        )
        if identity == AGENT_ID:
            async with failures.AsyncSessionLocal() as db:
                # The agent joins first: the transcript clock must not start.
                assert (await db.get(Session, sid)).started_at is None
        event = _event("track_published", sid, identity)
        event.track.type = api.TrackType.AUDIO
        await _handle_track_published(_request(app), event)
        await recordings_started()

    assert calls == ["caller-1"]  # no agent egress, no composite for one human
    async with failures.AsyncSessionLocal() as db:
        roles = {
            p.role: p.identity
            for p in (
                await db.execute(
                    select(SessionParticipant).where(SessionParticipant.session_id == sid)
                )
            ).scalars()
        }
    assert roles == {ParticipantRole.AGENT: AGENT_ID, ParticipantRole.CALLER: "caller-1"}


# --- connections ------------------------------------------------------------


@pytest.mark.parametrize(
    ("identity", "reason", "expected"),
    [
        ("caller-1", api.DisconnectReason.CLIENT_INITIATED, []),
        ("caller-1", api.DisconnectReason.ROOM_DELETED, []),
        ("caller-1", api.DisconnectReason.CONNECTION_TIMEOUT, ["dropped_connection"]),
        ("support-1", api.DisconnectReason.SIGNAL_CLOSE, ["dropped_connection"]),
        (AGENT_ID, api.DisconnectReason.CONNECTION_TIMEOUT, ["agent_error"]),
    ],
)
async def test_participant_left_reasons(app, identity, reason, expected) -> None:
    from app.routers.webhooks import _handle_participant_left

    sid = await _session()
    event = _event("participant_left", sid, identity, disconnect_reason=reason)
    for _ in range(2):  # LiveKit retries webhooks
        await _handle_participant_left(_request(app), event)
    assert await _types(sid) == expected


async def test_join_and_leave_times_come_from_livekit(app) -> None:
    from app.routers.webhooks import _handle_participant_joined, _handle_participant_left

    app.state.lkapi.egress = type(
        "E", (), {"start_participant_egress": _started}
    )()
    sid = await _session()
    joined_ms = int((NOW - timedelta(seconds=90)).timestamp() * 1000)
    joined = _event("participant_joined", sid, "caller-1", joined_at_ms=joined_ms)
    left = _event("participant_left", sid, "caller-1", joined_at_ms=joined_ms)
    left.created_at = int(NOW.timestamp())
    # LiveKit repeats the join after the leave: the times must not change.
    await _handle_participant_joined(_request(app), joined)
    await _handle_participant_left(_request(app), left)
    await _handle_participant_joined(_request(app), joined)
    # The agent's join webhook was lost; its leave webhook is enough.
    await _handle_participant_left(
        _request(app), _event("participant_left", sid, AGENT_ID, joined_at_ms=joined_ms)
    )
    async with failures.AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(SessionParticipant)
                .where(SessionParticipant.session_id == sid)
                .order_by(SessionParticipant.id)
            )
        ).scalars().all()
    caller, agent = rows
    assert int(caller.joined_at.timestamp() * 1000) == joined_ms
    assert caller.left_at.timestamp() == left.created_at
    assert (agent.role, agent.identity) == (ParticipantRole.AGENT, AGENT_ID)
    assert int(agent.joined_at.timestamp() * 1000) == joined_ms


async def _started(self, request):
    return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")


async def test_recording_start_is_the_start_of_the_file(app) -> None:
    sid = await _session()
    start_ns = 1793375717320593000
    info = api.EgressInfo(
        egress_id="EG_f", room_name=room_name_for(sid), started_at=start_ns,
        status=api.EgressStatus.EGRESS_COMPLETE,
        participant=api.ParticipantEgressRequest(),
        file_results=[
            api.FileInfo(
                filename="x/caller-participant-1.mp4", started_at=start_ns + 300_000_000,
                duration=1_000_000_000,
            )
        ],
    )
    async with failures.AsyncSessionLocal() as db:
        rec = await egress.apply_egress_info(db, sid, info)
        assert rec.started_at - egress.ts_to_datetime(start_ns) == timedelta(milliseconds=300)


async def test_connection_aborted(app) -> None:
    from app.routers.webhooks import _dispatch

    sid = await _session()
    await _dispatch(
        _request(app), _event("participant_connection_aborted", sid, "caller-1")
    )
    [row] = await _rows(sid)
    assert row.failure_type == "dropped_connection"
    assert row.detail["code"] == "CONNECTION_ABORTED"


# --- recordings -------------------------------------------------------------


async def test_refused_recording_is_cleared_when_a_later_start_works(app) -> None:
    from app.routers.webhooks import _handle_participant_joined

    class Egress:
        fail = True

        async def list_egress(self, request):
            return api.ListEgressResponse()

        async def start_participant_egress(self, request):
            if self.fail:
                raise api.ServerError(code="internal", msg="private words", status=500)
            return api.EgressInfo(egress_id=f"EG_{uuid.uuid4().hex[:8]}")

    app.state.lkapi.egress = Egress()
    sid = await _session()
    joined = _event("participant_joined", sid, "caller-1")
    await _handle_participant_joined(_request(app), joined)
    await recordings_started()
    [row] = await _rows(sid)
    assert row.failure_type == "recording_refused"
    assert row.detail == {
        "kind": "participant", "role": "caller", "code": "ServerError:internal",
    }
    Egress.fail = False
    await _handle_participant_joined(_request(app), joined)
    await recordings_started()
    assert await _rows(sid) == []


async def test_refused_after_the_limit_retries(app, monkeypatch) -> None:
    monkeypatch.setattr(egress, "START_RETRY_DELAYS", (0.0, 0.0))

    class Egress:
        async def start_participant_egress(self, request):
            raise api.ServerError(code="resource_exhausted", msg="limit", status=429)

    app.state.lkapi.egress = Egress()
    sid = await _session()
    await egress.start_participant_egress_with_retry(
        app.state.lkapi, sid, ParticipantRole.CALLER, "caller-1"
    )
    [row] = await _rows(sid)
    assert (row.failure_type, row.detail["code"]) == (
        "recording_refused", "ServerError:resource_exhausted",
    )


async def test_failed_egress_webhook(app) -> None:
    from app.routers.webhooks import _handle_egress

    sid = await _session()
    info = api.EgressInfo(
        egress_id="EG_x", room_name=room_name_for(sid),
        status=api.EgressStatus.EGRESS_FAILED, error="private words",
        participant=api.ParticipantEgressRequest(
            file_outputs=[api.EncodedFileOutput(filepath="x/caller-participant-1.mp4")]
        ),
    )
    event = api.WebhookEvent(event="egress_ended", egress_info=info)
    await _handle_egress(_request(app), event)
    await _handle_egress(_request(app), event)
    [row] = await _rows(sid)
    assert row.failure_type == "recording_failed"
    assert row.detail == {"kind": "participant", "role": "caller", "code": "failed"}


async def test_finished_session_checks(app) -> None:
    # Two people for 60 s, no agent, no recording at all.
    people = {"caller": (90, 0), "support": (60, 0)}
    sid = await _session(people, ended_at=NOW)
    await failures.check_finished_session(sid)
    await failures.check_finished_session(sid)
    assert await _types(sid) == ["agent_missing"] + ["recording_missing"] * 3

    # A complete AI-only session: nothing to report.
    sid = await _session({"caller": (60, 0), "agent": (59, 0)}, ended_at=NOW)
    async with failures.AsyncSessionLocal() as db:
        db.add(
            Recording(
                session_id=sid, egress_id="EG_ok", kind=RecordingKind.PARTICIPANT,
                role=ParticipantRole.CALLER, state=RecordingState.ACTIVE,
            )
        )
        await db.commit()
    await failures.check_finished_session(sid)
    assert await _rows(sid) == []

    # A very short call, and a test session without recording and agent.
    short = await _session({"caller": (3, 0)}, ended_at=NOW)
    unmetered = await _session(people, ended_at=NOW, recording_enabled=False)
    never = await _session({"agent": (60, 0)}, ended_at=NOW)
    for s in (short, unmetered, never):
        await failures.check_finished_session(s)
    assert await _rows(short) == []
    assert await _rows(unmetered) == []
    [row] = await _rows(never)
    assert (row.failure_type, row.detail["code"]) == ("unclean_end", "caller_never_joined")


async def test_refused_recording_is_not_also_missing(app) -> None:
    sid = await _session({"caller": (60, 0), "agent": (59, 0)}, ended_at=NOW)
    await failures.recording_refused(
        sid, RecordingKind.PARTICIPANT, ParticipantRole.CALLER, RuntimeError()
    )
    await failures.check_finished_session(sid)
    assert await _types(sid) == ["recording_refused"]


# --- sweeper ----------------------------------------------------------------


class _Rooms:
    def __init__(self, identities=(), error=None) -> None:
        self.identities, self.error, self.deleted = identities, error, []

    async def list_participants(self, request):
        if self.error:
            raise self.error
        return api.ListParticipantsResponse(
            participants=[api.ParticipantInfo(identity=i) for i in self.identities]
        )

    async def delete_room(self, request):
        self.deleted.append(request.room)


async def _sweep(rooms: _Rooms) -> int:
    lkapi = type("L", (), {"room": rooms})()
    return await idle_sweeper.close_abandoned_sessions(lkapi, timedelta(minutes=15))


OLD = {"updated_at": NOW - timedelta(hours=1)}


async def _state(sid) -> SessionState:
    async with failures.AsyncSessionLocal() as db:
        return (await db.get(Session, sid)).state


@pytest.mark.parametrize("identities", [["caller-1", AGENT_ID], ["support-1"], ["caller-1"]])
async def test_sweeper_keeps_a_live_call(app, identities) -> None:
    sid = await _session({"caller": (3600, None)}, **OLD)
    rooms = _Rooms(identities)
    assert await _sweep(rooms) == 0
    assert await _state(sid) == SessionState.ACTIVE
    assert rooms.deleted == []
    assert await _rows(sid) == []


@pytest.mark.parametrize(
    ("rooms", "code"),
    [
        (_Rooms([AGENT_ID, "EG_abc"]), "abandoned_room"),
        (_Rooms([]), "room_gone"),
        (_Rooms(error=api.ServerError(code="not_found", msg="", status=404)), "room_gone"),
    ],
)
async def test_sweeper_closes_an_abandoned_session(app, rooms, code) -> None:
    sid = await _session({"caller": (3600, 3000), "agent": (3600, None)}, **OLD)
    assert await _sweep(rooms) == 1
    assert await _state(sid) == SessionState.COMPLETED
    assert rooms.deleted == [room_name_for(sid)]
    unclean = [r for r in await _rows(sid) if r.failure_type == "unclean_end"]
    assert [r.detail["code"] for r in unclean] == [code]


async def test_sweeper_waits_when_it_cannot_know(app) -> None:
    # LiveKit gives no answer, or a person left a moment ago.
    sid = await _session({"caller": (3600, None)}, **OLD)
    assert await _sweep(_Rooms(error=TimeoutError())) == 0
    assert await _state(sid) == SessionState.ACTIVE
    async with failures.AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE session_participants SET left_at = now()")
        )
        await db.commit()
    assert await _sweep(_Rooms([])) == 0


# --- API --------------------------------------------------------------------


async def test_agent_reports_are_idempotent_and_hold_no_text(app, client) -> None:
    sid = await _session()
    report = {
        "client_failure_id": "01A", "type": "agent_slow_answer",
        "occurred_at": NOW.isoformat(), "detail": {"elapsed_ms": 7000, "limit_ms": 6000},
    }
    url = f"/v1/sessions/{sid}/failures"
    assert (await client.post(url, json={"failures": [report]})).status_code == 401
    for accepted in (1, 0):
        r = await client.post(url, json={"failures": [report]}, headers=SERVICE)
        assert (r.status_code, r.json()) == (200, {"accepted": accepted})
    for detail in ({"text": "x"}, {"code": "my card number is 1234"}):
        bad = {**report, "client_failure_id": "01B", "detail": detail}
        r = await client.post(url, json={"failures": [bad]}, headers=SERVICE)
        assert r.status_code == 422
    r = await client.post(
        f"/v1/sessions/{uuid.uuid4()}/failures", json={"failures": [report]}, headers=SERVICE
    )
    assert r.status_code == 404


async def test_needs_a_support_sign_in(app, client) -> None:
    paths = ("/v1/admin/failures", f"/v1/admin/failures/{uuid.uuid4()}")
    for path in paths:
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=SERVICE)).status_code == 401


@pytest.fixture
def admin(support_user, monkeypatch):
    from app.services import storage

    monkeypatch.setattr(storage, "make_signed_url", lambda _c, uri: f"https://signed/{uri[5:]}")


async def test_list_pages_and_filters(app, client, admin) -> None:
    ids = [await _session({"caller": (60, 0)}) for _ in range(3)]
    for i, sid in enumerate(ids):
        await failures.record(sid, "unclean_end", "k", occurred_at=NOW - timedelta(hours=i))
    await failures.record(ids[2], "agent_error", "e", occurred_at=NOW - timedelta(hours=3))
    old = await _session()
    await failures.record(old, "agent_error", "e", occurred_at=NOW - timedelta(days=40))

    first = (await client.get("/v1/admin/failures?limit=2")).json()
    assert [s["session_id"] for s in first["sessions"]] == [str(i) for i in ids[:2]]
    second = (
        await client.get("/v1/admin/failures", params={"before": first["next_before"]})
    ).json()
    assert [s["session_id"] for s in second["sessions"]] == [str(ids[2])]
    assert second["next_before"] is None
    assert second["sessions"][0]["counts"] == {"unclean_end": 1, "agent_error": 1}
    assert second["sessions"][0]["session_type"] == "ai_only"

    only = (await client.get("/v1/admin/failures?failure_type=agent_error")).json()
    assert [s["session_id"] for s in only["sessions"]] == [str(ids[2])]


async def test_detail_links_the_failure_to_the_recording(app, client, admin) -> None:
    start = NOW - timedelta(minutes=5)
    sid = await _session({"caller": (300, 0), "support": (290, 0)}, started_at=start, ended_at=NOW)
    async with failures.AsyncSessionLocal() as db:
        for kind, role, after in (
            (RecordingKind.PARTICIPANT, ParticipantRole.CALLER, 0),
            (RecordingKind.ROOM_COMPOSITE, None, 20),
        ):
            db.add(
                Recording(
                    session_id=sid, egress_id=f"EG_{kind.value}{sid}", kind=kind, role=role,
                    state=RecordingState.COMPLETE,
                    gcs_uri=f"gs://{get_settings().gcs_bucket}/{kind.value}.mp4",
                    started_at=start + timedelta(seconds=after), duration_ms=200_000,
                )
            )
        db.add(
            TranscriptUtterance(
                session_id=sid, client_utterance_id="u1", role=ParticipantRole.CALLER,
                identity="caller-1", source=UtteranceSource.AGENT_STT, start_ms=1000, text="Hello",
            )
        )
        await db.commit()
    for key, seconds in (("a", 10), ("b", 60), ("c", 290)):
        await failures.record(
            sid, "agent_error", key, occurred_at=start + timedelta(seconds=seconds)
        )

    body = (await client.get(f"/v1/admin/failures/{sid}")).json()
    kinds = {r["id"]: r["kind"] for r in body["recordings"]}
    got = [
        (f["session_offset_ms"], kinds.get(f["recording_id"]), f["recording_offset_ms"])
        for f in body["failures"]
    ]
    assert got == [
        (10_000, "participant", 10_000),  # before the composite started
        (60_000, "room_composite", 40_000),
        (290_000, None, None),  # after both files
    ]
    assert all(r["download_url"].startswith("https://signed/") for r in body["recordings"])
    assert body["transcript"] == [{"start_ms": 1000, "role": "caller", "text": "Hello"}]
    assert body["session"]["session_type"] == "human"
    assert (await client.get(f"/v1/admin/failures/{uuid.uuid4()}")).status_code == 404
