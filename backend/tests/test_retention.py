"""The retention job (scripts/retention.py) and the deletion of one call
(scripts/delete-call-data.py), on made-up data only (#2642)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
from sqlalchemy import func, select, text

from app.models import (
    CallEvent,
    ConsentEvent,
    DataPurge,
    ParticipantRole,
    Session,
    SessionParticipant,
    SessionState,
    TranscriptUtterance,
    UtteranceSource,
)
from app.services import consent

from . import conftest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
NOW = datetime(2032, 1, 10, tzinfo=UTC)
V2_START = datetime(2026, 12, 31, tzinfo=UTC)
OLD, NEW = "v1.0", "v2.0"


def _load(name: str, file: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / file)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


retention = _load("retention", "retention.py")
delete_call = _load("delete_call_data", "delete-call-data.py")


def psql(sql: str) -> str:
    """The scripts' psql, on the test database."""

    async def go() -> str:
        url = conftest.TEST_DATABASE_URL.replace("+asyncpg", "")
        conn = await asyncpg.connect(url)
        try:
            if sql.lstrip().startswith("SELECT"):
                return str(await conn.fetchval(sql))
            await conn.execute(sql.replace("VACUUM sessions, transcript_utterances, "
                                           "call_events;", ""))
            return ""
        finally:
            await conn.close()

    return asyncio.run(go())


class FakeBucket:
    def __init__(self) -> None:
        self.files: dict[str, SimpleNamespace] = {}
        self.fail = False

    def add(self, name: str, created: datetime, size: int = 10) -> None:
        def delete(if_generation_match=None):
            if self.fail:
                raise OSError("storage is down")
            assert if_generation_match in (None, 1)
            del self.files[name]

        self.files[name] = SimpleNamespace(
            name=name, size=size, time_created=created, generation=1, delete=delete)

    def list_blobs(self, *args, prefix: str = ""):
        return [f for n, f in sorted(self.files.items()) if n.startswith(prefix)]


@pytest.fixture
async def world(app, tmp_path):
    """Empty tables, a storage bucket and a mirror."""
    async with conftest._TestSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions, call_events, consent_events, data_purges,"
                              " media_access CASCADE"))
        await db.commit()
    root, state = tmp_path / "mirror", tmp_path / "state"
    for path in (root / "calls", root / "sessions", state):
        path.mkdir(parents=True)
    (state / "holds.json").write_text("[]")
    bucket = FakeBucket()

    class World:
        mirror = root

        def file(self, name: str, at: datetime, bucket_copy: bool = True) -> None:
            if bucket_copy:
                bucket.add(name, at)
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("made-up")
            os.utime(path, (at.timestamp(), at.timestamp()))

        async def session(self, at: datetime, caller: str | None, support: str | None = None,
                          joined: bool = False, state=SessionState.COMPLETED) -> str:
            async with conftest._TestSessionLocal() as db:
                s = Session(room_name=f"rs_{uuid.uuid4()}", state=state, created_at=at,
                            ended_at=at)
                db.add(s)
                await db.flush()
                for role, version in (("caller", caller), ("support", support)):
                    if version:
                        db.add(ConsentEvent(session_id=s.id, role=role, accepted=True,
                                            consent_text_version=version, occurred_at=at))
                if support or joined:
                    db.add(SessionParticipant(session_id=s.id, role=ParticipantRole.SUPPORT,
                                              identity="support-x", joined_at=at))
                db.add(TranscriptUtterance(
                    session_id=s.id, client_utterance_id="u1", role=ParticipantRole.CALLER,
                    identity="caller-x", source=UtteranceSource.AGENT_STT, start_ms=0,
                    text="made-up"))
                await db.commit()
                key = str(s.id)
            self.file(f"sessions/{key}/caller.mp4", at)
            return key

        async def meeting(self, code: str, sid: str, at: datetime, **people: str | None) -> None:
            """``people``: name -> accepted version, or None without an answer."""
            async with conftest._TestSessionLocal() as db:
                for name, version in people.items():
                    who = f"guest-{name}-00000000"
                    db.add(CallEvent(call_id=code, room_sid=sid, type="join", identity=who,
                                     server_ts=at, received_ts=at))
                    if version:
                        db.add(ConsentEvent(call_id=code, role="guest", identity=who,
                                            accepted=True, consent_text_version=version))
                    self.file(f"calls/{code}/{at:%Y%m%dT%H%M%SZ}_{who}.mp4", at)
                await db.commit()
            self.file(f"calls/{code}/{at:%Y%m%dT%H%M%SZ}_{sid}_events.jsonl", at)

        async def run(self, delete=False, now=NOW, query=psql, mirror_root=root, **policy):
            settings = {"v2_start": V2_START, "delete_enabled": delete, **policy}
            return await asyncio.to_thread(
                retention.run, policy=retention.Policy(**settings), bucket=bucket,
                mirror_root=mirror_root, psql=query, state=state, delete=delete, now=now)

        def units(self) -> dict[str, dict]:
            newest = max(state.glob("*-*.json"), key=lambda p: p.stat().st_mtime_ns)
            return {u["key"] + (u["room_sid"] or ""): u
                    for u in json.loads(newest.read_text())["units"]}

        async def count(self, model) -> int:
            async with conftest._TestSessionLocal() as db:
                return (await db.execute(select(func.count()).select_from(model))).scalar_one()

        def snapshot(self) -> tuple:
            return (sorted(bucket.files), sorted(str(p) for p in root.rglob("*")))

    w = World()
    w.bucket, w.state = bucket, state
    yield w
    async with conftest._TestSessionLocal() as db:
        await db.execute(text("TRUNCATE sessions, call_events, consent_events, data_purges,"
                              " media_access CASCADE"))
        await db.commit()


def ago(days: float) -> datetime:
    return NOW - timedelta(days=days)


def test_versions_and_defaults_match_the_backend():
    policy = retention.Policy.from_env({})
    assert policy.consented_versions == consent.TRAINING_CONSENT_VERSIONS
    assert consent.CONSENT_TEXT_VERSION in policy.consented_versions
    assert policy.consented_days == 1826
    assert not policy.delete_enabled and not policy.older_delete
    for bad in ({"RETENTION_CONSENTED_DAYS": "x"}, {"RETENTION_OLDER_DAYS": "0"}):
        with pytest.raises(retention.RetentionError):
            retention.Policy.from_env(bad)


async def test_groups_limits_and_shortest_consent(world):
    keep = await world.session(ago(1825), NEW, NEW)
    due = await world.session(ago(1827), NEW, NEW)
    mixed = await world.session(ago(40), NEW, OLD)
    silent = await world.session(ago(40), NEW, joined=True)  # the supporter gave no answer
    old = await world.session(datetime(2026, 11, 1, tzinfo=UTC), OLD)
    odd = await world.session(ago(1827), "v9.9")
    lost = await world.session(ago(40), None)  # newer than v2.0, but no answer stored
    live = await world.session(ago(1827), NEW, state=SessionState.ACTIVE)
    await world.meeting("team-a", "RM_one", ago(1827), ann=NEW, bob=NEW)
    await world.meeting("team-a", "RM_two", ago(40), ann2=NEW, bob2=None)
    await world.meeting("team-a", "RM_three", ago(40), ann3=NEW, bob3=NEW)
    before = world.snapshot()

    await world.run()

    got = {k: (u["group"], u["action"]) for k, u in world.units().items()}
    assert got == {
        keep: ("consented", "keep"), due: ("consented", "delete"),
        mixed: ("older", "list"), silent: ("older", "list"), old: ("older", "list"),
        odd: ("unknown", "keep"), lost: ("unknown", "keep"), live: ("open", "keep"),
        "team-aRM_one": ("consented", "delete"), "team-aRM_two": ("older", "list"),
        "team-aRM_three": ("consented", "keep"),
    }
    assert world.snapshot() == before  # a dry run deletes nothing
    assert await world.count(Session) == 8 and await world.count(DataPurge) == 0
    lists = list(world.state.glob("dry-run-*.json"))
    assert len(lists) == 1 and lists[0].stat().st_mode & 0o777 == 0o600


async def test_a_later_no_cancels_the_yes(world):
    key = await world.session(ago(40), NEW)
    async with conftest._TestSessionLocal() as db:
        db.add(ConsentEvent(session_id=uuid.UUID(key), role="caller", accepted=False,
                            consent_text_version=NEW))
        await db.commit()
    await world.run()
    assert world.units()[key]["group"] == "older"


async def test_delete_removes_bucket_rows_and_mirror_of_due_units_only(world):
    due = await world.session(ago(1827), NEW, NEW)
    keep = await world.session(ago(10), NEW, NEW)
    old = await world.session(datetime(2026, 11, 1, tzinfo=UTC), OLD)
    await world.meeting("team-b", "RM_one", ago(1827), ann=NEW)
    await world.meeting("team-b", "RM_two", ago(10), bob=NEW)

    result = await world.run(delete=True)

    assert result["deleted_units"] == 2
    files = "\n".join(world.bucket.files)
    assert due not in files and "ann" not in files and "RM_one" not in files
    assert keep in files and old in files and "bob" in files and "RM_two" in files
    assert not (world.mirror / "sessions" / due).exists()
    assert (world.mirror / "sessions" / old).exists()
    assert len(list((world.mirror / "calls/team-b").iterdir())) == 2
    assert await world.count(Session) == 2 and await world.count(TranscriptUtterance) == 2
    assert await world.count(CallEvent) == 1 and await world.count(DataPurge) == 1
    await world.run()  # nothing is due any more
    assert not [u for u in world.units().values() if u["action"] == "delete"]


async def test_older_calls_need_their_own_switch(world):
    old = await world.session(datetime(2026, 11, 1, tzinfo=UTC), OLD)
    await world.meeting("team-c", "RM_x", datetime(2026, 11, 1, tzinfo=UTC), ann=None)
    before = world.snapshot()
    await world.run(delete=True)
    assert world.snapshot() == before
    with pytest.raises(retention.RetentionError, match="V2_START"):
        await world.run(delete=True, older_delete=True, v2_start=None)
    assert world.snapshot() == before
    # Decision B: keep them for 5 years too.
    await world.run(older_days=1826, now=datetime(2027, 6, 1, tzinfo=UTC))
    assert world.units()[old]["action"] == "keep"
    # Decision A: delete them after 30 days.
    await world.run(delete=True, older_delete=True)
    assert not world.bucket.files and await world.count(CallEvent) == 0


async def test_nothing_is_deleted_without_the_setting_or_above_the_limit(world):
    for _ in range(3):
        await world.session(ago(1827), NEW)
    before = world.snapshot()
    with pytest.raises(retention.RetentionError, match="deletion is off"):
        await world.run(delete=True, delete_enabled=False)
    with pytest.raises(retention.RetentionError, match="3 units are due"):
        await world.run(delete=True, max_deletions=2)
    assert world.snapshot() == before and await world.count(Session) == 3


async def test_an_unreadable_source_stops_the_run(world, tmp_path):
    await world.session(ago(1827), NEW)
    before = world.snapshot()

    def down(sql: str) -> str:
        raise retention.RetentionError("the database is not reachable")

    with pytest.raises(retention.RetentionError, match="not reachable"):
        await world.run(delete=True, query=down)
    with pytest.raises(retention.RetentionError, match="no usable answer"):
        await world.run(delete=True, query=lambda sql: "")
    with pytest.raises(retention.RetentionError, match="mirror"):
        await world.run(delete=True, mirror_root=tmp_path / "not-mounted")
    (world.state / "holds.json").unlink()
    with pytest.raises(retention.RetentionError, match="holds"):
        await world.run(delete=True)
    assert world.snapshot() == before and await world.count(Session) == 1


async def test_files_without_rows_are_never_deleted(world):
    stray = str(uuid.uuid4())
    world.file(f"sessions/{stray}/caller.mp4", ago(3000))
    world.file("calls/team-d/unknown-name.bin", ago(3000))
    world.file("calls/team-e/20270201T000000Z_guest-ann-00000000.mp4", ago(1800))
    before = world.snapshot()
    await world.run(delete=True, older_delete=True)
    assert {u["group"] for u in world.units().values()} == {"unknown"}
    assert world.snapshot() == before


async def test_a_failed_storage_keeps_the_rows_for_the_next_run(world):
    await world.session(ago(1827), NEW)
    world.bucket.fail = True
    with pytest.raises(OSError):
        await world.run(delete=True)
    assert await world.count(Session) == 1
    world.bucket.fail = False
    await world.run(delete=True)
    assert await world.count(Session) == 0 and not world.bucket.files


async def test_a_hold_keeps_one_call_until_its_date(world):
    await world.meeting("team-f", "RM_one", ago(1827), ann=NEW)
    args = SimpleNamespace(command="hold", kind="call", key="team-f", reason="debugging",
                           until=(NOW + timedelta(days=5)).date().isoformat())
    retention.change_hold(world.state / "holds.json", args)
    before = world.snapshot()
    await world.run(delete=True)
    assert world.snapshot() == before
    assert "debugging" in world.units()["team-fRM_one"]["hold"]
    await world.run(delete=True, now=NOW + timedelta(days=6))
    assert not world.bucket.files


async def test_a_purge_on_request_also_reaches_the_mirror(world):
    """DELETE /v1/sessions/{id}/data cannot reach gx10; this job completes it."""
    key = await world.session(ago(2), NEW)
    async with conftest._TestSessionLocal() as db:
        (await db.get(Session, uuid.UUID(key))).state = SessionState.PURGED
        db.add(DataPurge(session_id=uuid.UUID(key), requested_by="a@example.com"))
        await db.commit()
    world.bucket.files.clear()
    await world.run(delete=True)
    assert not (world.mirror / "sessions" / key).exists()
    assert await world.count(Session) == 1  # the record of the purge stays


async def test_the_date_of_the_first_loss_by_the_bucket_rule(world):
    await world.session(ago(5), OLD)
    assert (await world.run())["first_consented_file_lost_by_bucket_rule"] is None
    await world.session(ago(3), NEW)
    result = await world.run()
    assert result["first_consented_file_lost_by_bucket_rule"] == ago(-27).isoformat()
    result = await world.run(bucket_rule_days=0)
    assert result["first_consented_file_lost_by_bucket_rule"] is None


@pytest.mark.parametrize("kind", ["session", "call"])
async def test_deletion_on_request_works_at_any_age(world, monkeypatch, kind):
    """scripts/delete-call-data.py: bucket, rows, consent answers and mirror."""
    key = await world.session(ago(1800), NEW, NEW)
    await world.meeting("team-g", "RM_one", ago(1800), ann=NEW, bob=NEW)
    from google.cloud import storage

    client = SimpleNamespace(list_blobs=lambda bucket, prefix: world.bucket.list_blobs(
        prefix=prefix))
    monkeypatch.setattr(storage, "Client", SimpleNamespace(
        from_service_account_info=lambda info: client))
    monkeypatch.setattr(delete_call, "_sync_module", lambda: SimpleNamespace(
        _load_env=lambda: {"GCP_CREDENTIALS_B64": "e30=", "GCS_BUCKET": "b"},
        DEFAULT_DEST=world.mirror))
    monkeypatch.setattr(delete_call, "psql", psql)
    monkeypatch.setattr(delete_call, "remote", lambda command, stdin="": "")
    monkeypatch.setattr(delete_call.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout="inactive"))
    target = key if kind == "session" else "team-g"
    monkeypatch.setattr(sys, "argv", ["delete-call-data.py", f"--{kind}", target, "--yes"])

    assert await asyncio.to_thread(delete_call.main) == 0

    assert not [n for n in world.bucket.files if target in n]
    assert not (world.mirror / f"{kind}s" / target).exists()
    left = {"session": (0, 2, 2), "call": (1, 0, 2)}[kind]
    assert (await world.count(Session), await world.count(CallEvent),
            await world.count(ConsentEvent)) == left


def test_a_checkout_without_credentials_gets_a_clear_message(monkeypatch, capsys, tmp_path):
    def no_file():
        raise FileNotFoundError(tmp_path / ".env")

    monkeypatch.setattr(retention, "_sync_module", lambda: SimpleNamespace(_load_env=no_file))
    monkeypatch.setattr(sys, "argv", ["retention.py", "--state", str(tmp_path)])
    assert retention.main() == 1
    assert "no backend/.env" in capsys.readouterr().err
