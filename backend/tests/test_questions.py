"""Questions of callers with the answers of the AI (#2907)."""

from __future__ import annotations

import ast
import csv
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.config import get_settings
from app.core.firebase_auth import AuthError
from app.db import engine
from app.deps import require_admin
from app.models import (
    AgentEvent,
    MediaAccess,
    Session,
    SessionFailure,
    SessionState,
    TranscriptUtterance,
)
from app.services.questions import KNOWN_TEXTS
from app.services.transcripts import export_transcript

URL = "/v1/admin/questions"
KEY = {"X-Service-Key": get_settings().service_api_key}
EMERGENCY = KNOWN_TEXTS["emergency"][-1]
RISK = KNOWN_TEXTS["risky"][-1]
REPEAT = KNOWN_TEXTS["repeat"][-1]
SENTENCE = "Yes, I accept sole responsibility for my actions."
START = datetime(2027, 1, 1, 12, tzinfo=UTC)
SOURCES = {"caller": "agent_stt", "agent": "agent_llm", "support": "support_stt"}


@pytest.fixture(autouse=True)
async def _clean(app, db, support_user):
    await db.execute(text("TRUNCATE sessions CASCADE"))
    await db.execute(text("TRUNCATE media_access"))
    await db.commit()


async def _call(db, client, *lines: tuple[str, str], hours: int = 0) -> uuid.UUID:
    """A call that sends its lines through the real ingest endpoint, one each second."""
    session = Session(
        room_name=f"rs_{uuid.uuid4().hex}", state=SessionState.COMPLETED,
        started_at=START + timedelta(hours=hours),
    )
    db.add(session)
    await db.commit()
    r = await _ingest(client, session.id, *lines)
    assert r.status_code == 200, r.text
    return session.id


async def _ingest(client, sid, *lines: tuple[str, str]):
    return await client.post(f"/v1/sessions/{sid}/utterances", headers=KEY, json={"utterances": [
        {
            "client_utterance_id": f"u{i}", "role": role, "identity": role,
            "source": SOURCES[role], "start_ms": i * 1000, "text": words,
        }
        for i, (role, words) in enumerate(lines)
    ]})


def _record(accepted=True, second=3.0, hours=0, **kw) -> dict:
    return {
        "client_event_id": "01JGAAAAAAAAAAAAAAAAAAAAAA", "accepted": accepted,
        "text_version": "risk-v1", "asked": RISK, "question": "Can I open the fuse box?",
        "words": SENTENCE if accepted else "No.",
        "occurred_at": (START + timedelta(hours=hours, seconds=second)).isoformat(), **kw,
    }


async def _save(client, sid, *args, headers=KEY, **kw):
    return await client.post(
        f"/v1/sessions/{sid}/responsibility", json=_record(*args, **kw), headers=headers
    )


async def _get(client, show="all", **params) -> list[dict]:
    r = await client.get(URL, params={"show": show, **params})
    assert r.status_code == 200, r.text
    return r.json()["questions"]


async def test_joins_sentences_and_flags_a_question_without_an_answer(client, db) -> None:
    sid = await _call(
        db, client,
        ("agent", "Hello. How can I help?"),
        ("caller", "My lamp is dark."), ("caller", " "), ("caller", "What can I do?"),
        ("agent", "Is it on?"), ("agent", "Look at the switch."),
        ("caller", "Is anybody there?"), ("support", "Yes, this is Dana."),
        ("caller", "Thank you."),
    )
    rows = await _get(client)
    assert [(r["question"], r["answer"], r["no_answer"], r["supporter_spoke"]) for r in rows] == [
        ("Thank you.", None, True, False),
        ("Is anybody there?", None, True, True),
        ("My lamp is dark. What can I do?", "Is it on? Look at the switch.", False, False),
    ]
    assert {r["session_id"] for r in rows} == {str(sid)} and {r["risk"] for r in rows} == {None}
    assert datetime.fromisoformat(rows[-1]["asked_at"]) == START + timedelta(seconds=1)
    assert len(await _get(client, "no_answer")) == 2
    assert await _get(client, "review") == []


async def test_emergency_also_if_the_caller_cut_the_answer(client, db) -> None:
    for said in (
        EMERGENCY, EMERGENCY.replace("'", "\u2019").upper(), f"Oh. {EMERGENCY}",
        "I can't help with that. If this",
    ):
        await _call(db, client, ("caller", said[:5]), ("agent", said))
    for said in ("I can", "I can't help with the lamp, but a technician can.", "%", "Go on."):
        await _call(db, client, ("caller", "Other"), ("agent", said))
    assert len(await _get(client, "emergency")) == len(await _get(client, "review")) == 4
    assert len(await _get(client)) == 8


async def test_a_risky_question_is_one_entry_with_its_record(client, db) -> None:
    sid = await _call(
        db, client,
        ("caller", "Can I open the fuse box?"), ("agent", RISK),
        ("caller", "Yes."), ("agent", REPEAT),
        ("caller", "Yes, I accept sole"), ("caller", "responsibility for my actions."),
        ("agent", "First, switch it off."),
        ("caller", "And then?"), ("agent", "Wait."),
    )
    # Before the record: a lost record must be visible, also with the right words.
    (risky,) = await _get(client, "review")
    assert (risky["risk"], risky["responsibility"]) == ("no_record", None)
    assert await _get(client, "no_record") == [risky]

    assert (await _save(client, sid, second=5.5)).json()["duplicate"] is False
    later, risky = await _get(client)
    assert (later["question"], later["answer"], later["risk"]) == ("And then?", "Wait.", None)
    assert (risky["question"], risky["answer"]) == ("Can I open the fuse box?", RISK)
    assert [(line["role"], line["text"]) for line in risky["follow_up"]] == [
        ("caller", "Yes."), ("agent", REPEAT), ("caller", SENTENCE),
        ("agent", "First, switch it off."),
    ]
    assert risky["risk"] == "accepted" and not risky["no_answer"]
    record = risky["responsibility"]
    assert (record["accepted"], record["text_version"], record["words"]) == (
        True, "risk-v1", SENTENCE,
    )
    assert datetime.fromisoformat(record["occurred_at"]) == START + timedelta(seconds=5.5)
    received = datetime.fromisoformat(record["received_at"])
    assert abs(datetime.now(UTC) - received) < timedelta(minutes=1)
    assert await _get(client, "accepted") == await _get(client, "review") == [risky]
    assert await _get(client, "not_accepted") == await _get(client, "no_record") == []


async def test_each_record_belongs_to_its_risky_question(client, db) -> None:
    """Only the record counts, not the words: here the words say the opposite."""
    sid = await _call(
        db, client,
        ("caller", "Risk one"), ("agent", RISK), ("caller", SENTENCE), ("agent", "A"),
        ("caller", "Risk two"), ("agent", RISK), ("caller", "No."), ("agent", "B"),
        ("caller", "Risk three"), ("agent", "This can be risky, and I"), ("caller", SENTENCE),
    )
    await _save(client, sid, False, second=2.5)
    await _save(client, sid, True, second=6.5, client_event_id="second-id")
    three, two, one = await _get(client, "review")
    assert [(r["question"], r["risk"], r["no_answer"]) for r in (one, two, three)] == [
        ("Risk one", "not_accepted", False),
        ("Risk two", "accepted", False),
        ("Risk three", "no_record", True),
    ]
    assert await _get(client, "no_answer") == [three]


async def test_a_record_with_another_clock(client, db) -> None:
    """The clock of the agent can be 5 s different. The question in the record decides."""
    lines = (("caller", "Risk one"), ("agent", RISK), ("caller", "No."), ("agent", "A"),
             ("caller", "Risk two"), ("agent", RISK), ("caller", SENTENCE), ("agent", "B"))
    sid = await _call(db, client, *lines)
    await _save(client, sid, False, second=-4.5, question="Risk  ONE")
    await _save(client, sid, True, second=1.5, question="Risk two", client_event_id="second-id")
    got = {r["question"]: r["risk"] for r in await _get(client, "review")}
    assert got == {"Risk one": "not_accepted", "Risk two": "accepted"}
    # Other words: the last risky question before the record.
    sid = await _call(db, client, *lines, hours=1)
    await _save(client, sid, False, second=2.5, hours=1, question="x")
    await _save(client, sid, True, second=6.5, hours=1, question="x", client_event_id="second-id")
    two, one = (await _get(client, "review"))[:2]
    assert (one["risk"], two["risk"]) == ("not_accepted", "accepted")
    # Too long before the question: not its record.
    sid = await _call(db, client, *lines, hours=2)
    await _save(client, sid, second=-5.5, hours=2, question="Risk one")
    assert {r["risk"] for r in (await _get(client, "review"))[:2]} == {"no_record"}


async def test_a_slow_list_stops(client, db, monkeypatch) -> None:
    await _call(db, client, ("caller", "Q"), ("agent", EMERGENCY))
    slow = select(func.pg_sleep(5))
    monkeypatch.setattr("app.routers.questions.STATEMENT_TIMEOUT_MS", 50)
    with monkeypatch.context() as m:
        m.setattr("app.routers.questions.questions.query", lambda **_: slow)
        for path in (URL, f"{URL}/export.csv"):
            r = await client.get(path)
            assert (r.status_code, r.json()["error"]["code"]) == (503, "too_slow")
    # The limit is only for the list.
    assert await db.scalar(text("SHOW statement_timeout")) == "0"


async def test_an_error_of_the_database_has_no_words() -> None:
    with pytest.raises(DBAPIError) as error:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT * FROM no_such_table WHERE a = :a"), {"a": "private"})
    assert "private" not in str(error.value) and "no_such_table" in str(error.value)
    await engine.dispose()


async def test_an_emergency_or_a_new_risk_in_the_reply_is_not_hidden(client, db) -> None:
    await _call(
        db, client,
        ("caller", "Risk one"), ("agent", RISK), ("caller", "Risk two"), ("agent", RISK),
        ("caller", "It burns!"), ("agent", EMERGENCY),
    )
    rows = await _get(client, "review")
    assert [(r["question"], r["emergency"], r["risk"], r["follow_up"]) for r in rows] == [
        ("It burns!", True, None, []),
        ("Risk two", False, "no_record", []),
        ("Risk one", False, "no_record", []),
    ]


async def test_a_record_is_stored_one_time_and_never_changed(client, db) -> None:
    sid = await _call(db, client, ("caller", "Q"), ("agent", RISK), ("caller", SENTENCE))
    other = await _call(db, client, ("caller", "Q"))
    sent = [await _save(client, sid), await _save(client, sid, False), await _save(client, other)]
    assert [(r.status_code, r.json()["duplicate"]) for r in sent] == [
        (200, False), (200, True), (200, False),
    ]
    rows = (await db.execute(
        select(AgentEvent).where(AgentEvent.session_id == sid)
    )).scalars().all()
    assert [(r.event_type, r.actor, r.payload["words"]) for r in rows] == [
        ("responsibility_accepted", "agent", SENTENCE),
    ]
    assert rows[0].occurred_at == START + timedelta(seconds=3)
    # Other events have no id from the agent: they are never equal.
    db.add_all(AgentEvent(session_id=sid, event_type="mode_changed", actor="system", payload={})
               for _ in range(2))
    await db.commit()


async def test_who_can_send_a_record(client, db) -> None:
    sid = await _call(db, client, ("caller", "Q"))
    assert (await _save(client, sid, headers={})).status_code == 401
    assert (await _save(client, sid, headers={"X-Service-Key": "x"})).status_code == 401
    # The sign-in of a support person is not enough.
    assert (await _save(client, sid, headers={"Authorization": "Bearer t"})).status_code == 401
    assert (await _save(client, uuid.uuid4())).status_code == 404
    assert (await _save(client, sid, occurred_at="2027-01-01T12:00:00")).status_code == 422
    assert (await _save(client, sid, client_event_id="")).status_code == 422
    for when in ("0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"):
        assert (await _save(client, sid, occurred_at=when)).status_code == 422
    assert (await db.execute(select(AgentEvent.id))).all() == []


async def test_a_zero_character_does_not_lose_the_record(client, db) -> None:
    sid = await _call(db, client, ("caller", "Q"))
    r = await _save(client, sid, words="Yes,\x00 I", question="\x00Q", asked="R\x00")
    assert r.status_code == 200
    payload = (await db.execute(select(AgentEvent.payload))).scalar_one()
    assert (payload["words"], payload["question"], payload["asked"]) == ("Yes, I", "Q", "R")


async def test_the_export_has_the_record(client, db) -> None:
    sid = await _call(
        db, client, ("caller", "Q"), ("agent", RISK), ("caller", "x"), ("agent", "Help.")
    )
    words = 'Yes, I "accept"\n[00:09] Caller: no'
    await _save(client, sid, second=2.5, words=words)
    await _save(client, sid, False, second=90, client_event_id="second-id")
    files: dict[str, str] = {}

    class Blob:
        def __init__(self, name):
            self.name = name.rpartition("/")[2]

        def upload_from_string(self, text, content_type):
            files[self.name] = text

    bucket = type("B", (), {"blob": lambda self, name: Blob(name)})()
    storage = type("C", (), {"bucket": lambda self, name: bucket})()
    await export_transcript(db, storage, await db.get(Session, sid))

    lines = files["transcript.txt"].splitlines()
    assert lines[2:] == [
        "[00:02] Caller: x",
        "[00:02] *** RESPONSIBILITY ACCEPTED (risk-v1) 2027-01-01T12:00:02.500000Z: "
        f"{json.dumps(words)} ***",
        "[00:03] Assistant: Help.",
        "[01:30] *** RESPONSIBILITY NOT ACCEPTED (risk-v1) 2027-01-01T12:01:30Z: "
        '"No." ***',
    ]
    rows = [json.loads(line) for line in files["transcript.jsonl"].splitlines()]
    assert [r.get("event") for r in rows] == [
        None, None, None, None, "responsibility_accepted", "responsibility_declined",
    ]
    log = json.loads(files["session.json"])["responsibility"]
    assert log == rows[4:] and log[0]["words"] == words and log[0]["asked"] == RISK
    assert log[0]["received_at"] and log[0]["start_ms"] == 2500


async def test_search_takes_the_words_as_text(client, db) -> None:
    await _call(db, client, ("caller", "Is 100% ok?"), ("agent", "A_b"))
    await _call(db, client, ("caller", "Is 1000 ok?"), ("agent", "Axb"))
    await _call(
        db, client, ("caller", "Q"), ("agent", RISK), ("caller", "Maybe"), ("agent", "Later")
    )
    assert [r["question"] for r in await _get(client, q="100%")] == ["Is 100% ok?"]
    assert [r["question"] for r in await _get(client, q="a_B")] == ["Is 100% ok?"]
    assert [r["question"] for r in await _get(client, q="maybe")] == ["Q"]
    assert [r["question"] for r in await _get(client, q="LATER")] == ["Q"]
    assert await _get(client, q="'; DROP TABLE sessions; --") == []
    assert len(await _get(client)) == 3


async def test_dates_and_pages(client, db) -> None:
    # The same time in two calls: no row can be lost between pages.
    for hours in (0, 0, 0, 24, 48):
        await _call(db, client, ("caller", f"h{hours}"), ("agent", "A"), hours=hours)
    day = (START + timedelta(hours=24)).isoformat()
    after = (START + timedelta(hours=48)).isoformat()
    assert [r["question"] for r in await _get(client, since=day, until=after)] == ["h24"]
    seen, cursor = [], None
    for size in (2, 2, 1):
        page = (await client.get(URL, params={
            "show": "all", "limit": 2, **({"cursor": cursor} if cursor else {}),
        })).json()
        assert len(page["questions"]) == size
        seen += page["questions"]
        cursor = page["next_cursor"]
    assert cursor is None and len({r["id"] for r in seen}) == 5
    assert [r["question"] for r in seen] == ["h48", "h24", "h0", "h0", "h0"]


@pytest.mark.parametrize(
    "params,status",
    [
        ({"cursor": "x"}, 400), ({"cursor": "é"}, 400), ({"cursor": "MjAyNywx"}, 400),
        ({"since": "0001-01-01T00:00:00+14:00"}, 422),
        ({"until": "9999-12-31T23:59:59-14:00"}, 422),
        ({"until": "1999-12-31"}, 422), ({"cursor": "OTk5OS0xMi0zMVQyMzo1OTo1OS0xNDowMCwx"}, 400),
        ({"show": "x"}, 422), ({"q": "a\x00"}, 422), ({"q": "a" * 201}, 422), ({"limit": 201}, 422),
    ],
)
async def test_bad_input(client, params, status) -> None:
    assert (await client.get(URL, params=params)).status_code == status


async def test_csv_has_no_formulas(client, db) -> None:
    sid = await _call(
        db, client, ("caller", '=HYPERLINK("http://x","y"), please'), ("agent", RISK),
        ("caller", " +1"), ("agent", "@SUM(A1)"),
    )
    await _call(db, client, ("caller", "\uff1d1+1"), ("agent", EMERGENCY), hours=-1)
    await _save(client, sid, words="-1+1")
    r = await client.get(f"{URL}/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.headers["x-truncated"] == "false"
    _, first, second = csv.reader(io.StringIO(r.text.removeprefix("\ufeff")))
    assert first[2:10] == [
        "no", "accepted", '\'=HYPERLINK("http://x","y"), please', RISK,
        "Caller:  +1\nAI: @SUM(A1)", "'-1+1", "risk-v1", "2027-01-01T12:00:03Z",
    ]
    assert second[2:6] == ["yes", "", "'\uff1d1+1", EMERGENCY]


async def test_csv_says_that_it_is_cut(client, db, monkeypatch) -> None:
    monkeypatch.setattr("app.routers.questions.MAX_CSV_ROWS", 1)
    await _call(db, client, ("caller", "a"), ("caller", "b"), ("agent", "A"), ("caller", "c"))
    r = await client.get(f"{URL}/export.csv?show=all")
    assert r.headers["x-truncated"] == "true" and len(r.text.splitlines()) == 2


async def test_the_words_are_data_and_each_read_is_logged(client, db) -> None:
    words = "<img src=x onerror=alert(1)>"
    sid = await _call(db, client, ("caller", words), ("agent", "A"), ("caller", "b"))
    db.add(SessionFailure(session_id=sid, failure_type="x", dedupe_key="k", source="agent",
                          detail={}, occurred_at=START))
    await db.commit()
    other = await _call(db, client, ("caller", "c"))
    r = await client.get(URL, params={"show": "all"})
    assert r.headers["content-type"] == "application/json"  # the page shows it as text
    rows = {q["question"]: q for q in r.json()["questions"]}
    assert rows[words]["has_call_page"] and not rows["c"]["has_call_page"]
    await client.get(f"{URL}/export.csv?show=all")
    log = (await db.execute(
        select(MediaAccess.viewer, MediaAccess.kind, MediaAccess.target, MediaAccess.items)
    )).all()
    assert sorted(log) == sorted(
        ("a@example.com", kind, f"session/{s}", n)
        for kind in ("questions", "questions_csv") for s, n in ((sid, 2), (other, 1))
    )


async def test_no_access_without_the_right_account(app, client, monkeypatch) -> None:
    """test_calls.py checks real tokens of lgitech.net and of other domains."""
    app.dependency_overrides.clear()

    class Refuses:
        def verify(self, token):
            raise AuthError("domain_not_allowed")

    monkeypatch.setattr("app.deps._get_verifier", Refuses)
    for path in (URL, f"{URL}/export.csv"):
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=KEY)).status_code == 401
        other = {"Authorization": "Bearer t"}
        assert (await client.get(path, headers=other)).status_code == 403


async def test_purge_removes_the_questions_and_a_late_batch_stays_out(
    app, client, db, monkeypatch
) -> None:
    async def nothing(*_):
        return 0

    monkeypatch.setattr("app.services.storage.delete_session_objects", nothing)
    monkeypatch.setattr("app.services.egress.reconcile_recordings", nothing)
    app.dependency_overrides[require_admin] = lambda: type("A", (), {"email": "a@test"})()
    lines = (("caller", "private"), ("agent", EMERGENCY))
    sid = await _call(db, client, *lines)
    kept = await _call(db, client, ("caller", "other"), ("agent", EMERGENCY))
    for call in (sid, kept):
        assert (await _save(client, call)).status_code == 200
    assert len(await _get(client)) == 2
    assert (await client.delete(f"/v1/sessions/{sid}/data")).status_code == 200
    assert [r["session_id"] for r in await _get(client)] == [str(kept)]
    assert "private" not in (await client.get(f"{URL}/export.csv?show=all")).text
    # A late end of the call does not open the purged session again.
    assert (await client.post(f"/v1/sessions/{sid}/end", headers=KEY)).status_code == 202
    session = await db.get(Session, sid, populate_existing=True)
    assert session.state == SessionState.PURGED
    # The agent did not hear that its batch arrived, and sends it again.
    assert (await _ingest(client, sid, *lines)).status_code == 404
    assert (await _save(client, sid)).status_code == 404
    records = (await db.execute(select(AgentEvent.session_id))).scalars().all()
    assert records == [kept]
    left = select(TranscriptUtterance.id).where(TranscriptUtterance.session_id == sid)
    assert (await db.execute(left)).all() == []
    await db.execute(update(Session).where(Session.id == kept).values(state=SessionState.PURGED))
    await db.commit()
    assert await _get(client) == []


def test_the_fixed_texts_of_the_agent_are_known() -> None:
    """A new wording in the agent must come into KNOWN_TEXTS too."""
    path = Path(__file__).parents[2] / "agent" / "agent" / "plan.py"
    found: dict[str, str] = {}
    # Only the texts of the module: the backend does not have the packages of the agent.
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant | ast.JoinedStr):
            exec(compile(ast.Module([node], []), str(path), "exec"), {}, found)  # noqa: S102
    names = {"DECLINED_TEXT": "emergency", "RISK_QUESTION": "risky", "RISK_REPEAT": "repeat"}
    if not names.keys() & found.keys():
        pytest.skip("the agent does not have the fixed texts yet (#2906)")
    for name, kind in names.items():
        assert found[name] in KNOWN_TEXTS[kind], name
