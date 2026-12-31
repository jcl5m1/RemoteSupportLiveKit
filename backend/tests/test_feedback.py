"""Spoken feedback API (#2617)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from app.config import get_settings
from app.deps import require_admin, require_support_user
from app.models import (
    ConsentEvent,
    MediaAccess,
    ParticipantRole,
    Recording,
    RecordingKind,
    RecordingState,
    Session,
    SessionFeedback,
    SessionState,
)

KEY = {"X-Service-Key": get_settings().service_api_key}
FID = "01JGAAAAAAAAAAAAAAAAAAAAAA"


def _body(**kw) -> dict:
    return {
        "comment": "The answer was too slow.",
        "status": "complete",
        "start_ms": 12000,
        "end_ms": 15000,
        "occurred_at": "2026-12-30T06:00:00+00:00",
        "last_question": "What is this button?",
        "last_answer": "It is the power button.",
        "agent_mode": "SOLO",
        "ai_enabled": True,
        **kw,
    }


async def _session(db, *consents: tuple[bool, str], **kw) -> uuid.UUID:
    session = Session(room_name=f"rs_{uuid.uuid4().hex}", state=SessionState.ACTIVE, **kw)
    db.add(session)
    await db.flush()
    for accepted, version in consents:
        db.add(
            ConsentEvent(session_id=session.id, accepted=accepted, consent_text_version=version)
        )
        await db.flush()
    await db.commit()
    return session.id


async def _rows(db, sid) -> list[SessionFeedback]:
    result = await db.execute(select(SessionFeedback).where(SessionFeedback.session_id == sid))
    return list(result.scalars())


@pytest.mark.parametrize(
    "consents,version,training",
    [
        # The old text named only the support request: never for training.
        ([(True, "v1.0")], "v1.0", False),
        ([(True, "v2.0")], "v2.0", True),
        ([(False, "v2.0")], None, False),
        ([(True, "v2.0"), (False, "v2.0")], None, False),
        ([], None, False),
        # The caller saw the old text; a supporter accepted the new one later.
        ([(True, "v1.0"), (True, "v2.0")], "v1.0", False),
        ([(True, "v2.0"), (True, "v1.0")], "v1.0", False),
        ([(True, "v2.0"), (True, "v2.0")], "v2.0", True),
        ([(True, "v9.9")], "v9.9", False),  # an unknown text
    ],
)
async def test_training_needs_the_text_that_names_it(
    client, db, consents, version, training
) -> None:
    sid = await _session(db, *consents)
    r = await client.put(f"/v1/sessions/{sid}/feedback/{FID}", json=_body(), headers=KEY)
    assert r.status_code == 200
    assert r.json() == {"client_feedback_id": FID, "training_allowed": training}
    (row,) = await _rows(db, sid)
    assert (row.consent_text_version, row.training_allowed) == (version, training)
    assert row.comment == "The answer was too slow."
    assert (row.last_question, row.last_answer) == (
        "What is this button?",
        "It is the power button.",
    )


async def test_second_put_changes_the_same_row(client, db) -> None:
    sid = await _session(db, (True, "v1.0"))
    url = f"/v1/sessions/{sid}/feedback/{FID}"
    await client.put(url, json=_body(status="partial"), headers=KEY)
    # A newer answer must not open the old words for training.
    db.add(ConsentEvent(session_id=sid, accepted=True, consent_text_version="v2.0"))
    await db.commit()
    r = await client.put(url, json=_body(comment="Too slow. Too quiet."), headers=KEY)
    assert r.status_code == 200
    (row,) = await _rows(db, sid)
    assert (row.comment, row.status) == ("Too slow. Too quiet.", "complete")
    assert (row.consent_text_version, row.training_allowed) == ("v1.0", False)
    assert r.json()["training_allowed"] is False


async def test_delete(client, db) -> None:
    sid = await _session(db, (True, "v2.0"))
    url = f"/v1/sessions/{sid}/feedback/{FID}"
    await client.put(url, json=_body(), headers=KEY)
    for _ in range(2):
        assert (await client.delete(url, headers=KEY)).status_code == 204
    assert await _rows(db, sid) == []


async def test_only_the_agent(client, db) -> None:
    sid = await _session(db, (True, "v2.0"))
    url = f"/v1/sessions/{sid}/feedback/{FID}"
    assert (await client.put(url, json=_body())).status_code == 401
    assert (await client.delete(url)).status_code == 401


async def test_bad_input(client, db) -> None:
    sid = await _session(db)
    for path, body, code in (
        (f"/v1/sessions/{sid}/feedback/{FID}", _body(comment=""), 422),
        (f"/v1/sessions/{sid}/feedback/x", _body(), 422),
        (f"/v1/sessions/{uuid.uuid4()}/feedback/{FID}", _body(), 404),
    ):
        assert (await client.put(path, json=body, headers=KEY)).status_code == code


async def test_purge_deletes_it_and_a_late_retry_stays_out(app, client, db, monkeypatch) -> None:
    async def no_objects(*_):
        return 0

    monkeypatch.setattr("app.services.storage.delete_session_objects", no_objects)
    app.dependency_overrides[require_admin] = lambda: type("A", (), {"email": "a@test"})()
    sid = await _session(db, (True, "v2.0"))
    url = f"/v1/sessions/{sid}/feedback/{FID}"
    await client.put(url, json=_body(), headers=KEY)
    assert (await client.delete(f"/v1/sessions/{sid}/data")).status_code == 409  # active
    assert len(await _rows(db, sid)) == 1
    await db.execute(update(Session).where(Session.id == sid).values(state=SessionState.COMPLETED))
    await db.commit()
    r = await client.delete(f"/v1/sessions/{sid}/data")
    assert r.status_code == 200
    assert (await client.put(url, json=_body(), headers=KEY)).status_code == 404
    assert await _rows(db, sid) == []


async def test_session_keeps_the_app_version(client, db) -> None:
    new = await client.post(
        "/v1/sessions",
        json={
            "device_id": "d1",
            "display_name": "Sam",
            "app_version": "261230_010203",
            "app_platform": "android",
        },
    )
    old = await client.post("/v1/sessions", json={"device_id": "d1", "display_name": "Sam"})
    found = [
        await db.get(Session, uuid.UUID(r.json()["session_id"])) for r in (new, old)
    ]
    assert [(s.app_version, s.app_platform) for s in found] == [
        ("261230_010203", "android"),
        (None, None),
    ]


# --- the support page --------------------------------------------------------


def _supporter():
    return type("S", (), {"email": "s@example.com"})()


async def test_support_only(client) -> None:
    assert (await client.get("/v1/admin/feedback")).status_code == 401
    assert (await client.get("/v1/admin/feedback", headers=KEY)).status_code == 401


async def test_support_sees_feedback_of_a_session_without_failures(app, client, db) -> None:
    app.dependency_overrides[require_support_user] = _supporter
    start = datetime.now(UTC) - timedelta(minutes=5)
    sid = await _session(
        db, (True, "v1.0"), started_at=start, app_version="261230_010203", app_platform="android"
    )
    # The recording started 2 s after the session.
    rec = Recording(
        session_id=sid,
        egress_id=f"EG_{uuid.uuid4().hex}",
        kind=RecordingKind.PARTICIPANT,
        role=ParticipantRole.CALLER,
        state=RecordingState.COMPLETE,
        started_at=start + timedelta(seconds=2),
        duration_ms=60000,
        gcs_uri="gs://ci-bucket/x.mp4",
    )
    db.add(rec)
    await db.commit()
    when = (start + timedelta(seconds=12)).isoformat()
    await client.put(
        f"/v1/sessions/{sid}/feedback/{FID}", json=_body(occurred_at=when), headers=KEY
    )

    detail = (await client.get(f"/v1/admin/failures/{sid}")).json()
    assert detail["failures"] == []
    assert detail["session"]["last_failure_at"] is None
    assert detail["session"]["app_version"] == "261230_010203"
    (f,) = detail["feedback"]
    assert (f["comment"], f["training_allowed"]) == ("The answer was too slow.", False)
    assert (f["session_offset_ms"], f["recording_id"], f["recording_offset_ms"]) == (
        12000,
        rec.id,
        10000,
    )

    listed = (await client.get("/v1/admin/feedback")).json()["feedback"]
    assert [
        (x["app_version"], x["app_platform"]) for x in listed if x["session_id"] == str(sid)
    ] == [("261230_010203", "android")]
    log = await db.execute(
        select(MediaAccess.viewer, MediaAccess.kind).where(MediaAccess.target == f"session/{sid}")
    )
    assert sorted(log.all()) == [("s@example.com", "failure_detail"), ("s@example.com", "feedback")]


async def test_list_pages(app, client, db) -> None:
    app.dependency_overrides[require_support_user] = _supporter
    await db.execute(text("TRUNCATE session_feedback"))
    await db.commit()
    sid = await _session(db, (True, "v2.0"))
    now = datetime.now(UTC)
    for i in range(3):
        body = _body(comment=f"c{i}", occurred_at=(now - timedelta(minutes=i)).isoformat())
        await client.put(f"/v1/sessions/{sid}/feedback/{FID}{i}", json=body, headers=KEY)
    first = (await client.get("/v1/admin/feedback?limit=2")).json()
    assert [f["comment"] for f in first["feedback"]] == ["c0", "c1"]
    rest = await client.get("/v1/admin/feedback", params={"before": first["next_before"]})
    assert [f["comment"] for f in rest.json()["feedback"]] == ["c2"]
    assert rest.json()["next_before"] is None
