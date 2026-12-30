#!/usr/bin/env python3
"""Retention of call data: bucket, database rows and the gx10 mirror (#2642).

The default is a dry run: it deletes nothing and writes a private list. Rules
and settings: docs/08-security-compliance.md, "Retention & deletion". Run it on
gx10 with the backend venv:

  backend/.venv/bin/python scripts/retention.py            # dry run
  backend/.venv/bin/python scripts/retention.py --delete   # needs RETENTION_DELETE_ENABLED=true
  backend/.venv/bin/python scripts/retention.py hold call <code> --reason ".." --until 2027-06-30
  backend/.venv/bin/python scripts/retention.py unhold call <code>

A unit is one support session, or one meeting (LiveKit room instance) of an open
call. A call code can be used again, so one code can have several units.

It deletes nothing at all if a source cannot be read or if more units are due
than RETENTION_MAX_DELETIONS. It never deletes a unit with an unknown consent
version or an unknown age.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
HOST = "johnny_lgitech_net@35.253.224.64"
KEY = Path.home() / ".ssh/google_compute_engine"
DEFAULT_STATE = Path.home() / ".local/state/remote-support-retention"

CALL_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]")
SID = re.compile(r"RM_\w+")
EVENTS_FILE = re.compile(r"\d{8}T\d{6}Z_(RM_\w+)_events\.jsonl")
# LiveKit's list of the files of one egress, and the file names before 2026-10-27.
OTHER_FILE = re.compile(
    r"EG_\w+\.json|\d{4}-\d\d-\d\dT\d{6}_guest-[a-z0-9-]+_\w+\.(?:webm|ogg|mp4)")
PERSON_FILE = re.compile(r"(?:photos/)?\d{8}T\d{6}(?:\d{3})?Z_(guest-[a-z0-9-]+)[_.].+")

# Groups. CONSENTED: every person accepted a text that names training.
CONSENTED, OLDER, NONE, PURGED, UNKNOWN, OPEN = (
    "consented", "older", "none", "purged", "unknown", "open")


class RetentionError(Exception):
    """The run must stop, and it must delete nothing."""


def _flag(value: str) -> bool:
    return value.strip().lower() == "true"


@dataclass(frozen=True)
class Policy:
    delete_enabled: bool = False
    consented_days: int = 1826  # 5 years
    consented_versions: frozenset[str] = frozenset({"v2.0"})
    older_versions: frozenset[str] = frozenset({"v1.0"})
    # Calls with an older text or no stored consent: the user has not decided.
    older_days: int = 30
    older_delete: bool = False
    # Release time of text v2.0. A later call without a stored answer is an
    # error in the data, not an old call.
    v2_start: datetime | None = None
    max_deletions: int = 20
    # Age of the delete rule on sessions/ in the bucket; 0 after its change.
    bucket_rule_days: int = 30

    @classmethod
    def from_env(cls, env: dict[str, str]) -> Policy:
        def get(name: str, default: str) -> str:
            return env.get(f"RETENTION_{name}", "").strip() or default

        try:
            start = get("V2_START", "")
            policy = cls(
                delete_enabled=_flag(get("DELETE_ENABLED", "false")),
                consented_days=int(get("CONSENTED_DAYS", "1826")),
                older_days=int(get("OLDER_DAYS", "30")),
                older_delete=_flag(get("OLDER_DELETE", "false")),
                v2_start=_time(start) if start else None,
                max_deletions=int(get("MAX_DELETIONS", "20")),
                bucket_rule_days=int(get("BUCKET_RULE_DAYS", "30")),
            )
        except ValueError as exc:
            raise RetentionError(f"bad RETENTION_ setting: {exc}") from None
        if policy.consented_days < 30 or policy.older_days < 30 or policy.max_deletions < 0:
            raise RetentionError("a RETENTION_ setting is below the lowest permitted value")
        return policy


@dataclass
class File:
    name: str  # path from the root of the bucket or the mirror
    size: int
    created: datetime | None
    ref: Any = None  # bucket: the blob; mirror: the path


@dataclass
class Unit:
    kind: str  # session | call
    key: str  # session id or call code
    sid: str | None = None  # open calls: the room instance
    group: str = UNKNOWN
    why: str = ""
    first: datetime | None = None  # first row of an open call
    last: datetime | None = None  # newest known activity
    rows: dict[str, int] = field(default_factory=dict)
    people: set[str] = field(default_factory=set)
    bucket: list[File] = field(default_factory=list)
    mirror: list[File] = field(default_factory=list)
    hold: str | None = None
    due_at: datetime | None = None
    action: str = "keep"  # keep | list (due, but not permitted) | delete

    def seen(self, *times: datetime | None) -> None:
        known = [t for t in (self.last, *times) if t]
        self.last = max(known) if known else None


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --- Read ------------------------------------------------------------------

# to_jsonb(row) also works before the migration that adds a column.
READ_SQL = """
SELECT json_build_object(
 'sessions', (SELECT coalesce(json_agg(json_build_object('id', s.id, 'state', s.state,
     'created_at', s.created_at, 'ended_at', s.ended_at)), '[]') FROM sessions s),
 'participants', (SELECT coalesce(json_agg(json_build_object('session_id', p.session_id,
     'role', p.role, 'joined_at', p.joined_at, 'left_at', p.left_at)), '[]')
     FROM session_participants p),
 'consents', (SELECT coalesce(json_agg(to_jsonb(c) - 'ip_address' - 'user_agent'
     - 'display_name' ORDER BY c.id), '[]') FROM consent_events c),
 'utterances', (SELECT coalesce(json_object_agg(session_id, n), '{}') FROM
     (SELECT session_id, count(*) n FROM transcript_utterances GROUP BY 1) u),
 'recordings', (SELECT coalesce(json_object_agg(session_id, n), '{}') FROM
     (SELECT session_id, count(*) n FROM recordings GROUP BY 1) r),
 'purged', (SELECT coalesce(json_agg(DISTINCT session_id), '[]') FROM data_purges),
 'meetings', (SELECT coalesce(json_agg(json_build_object('call_id', m.call_id,
     'sid', m.room_sid, 'first', m.first, 'last', m.last, 'n', m.n,
     'people', m.people)), '[]') FROM
     (SELECT call_id, room_sid, min(server_ts) AS first,
        max(greatest(server_ts, received_ts)) AS last, count(*) n,
        array_remove(array_agg(DISTINCT identity), NULL) people
      FROM call_events GROUP BY 1, 2) m)
);
"""


def read_rows(psql: Callable[[str], str]) -> dict[str, Any]:
    try:
        rows = json.loads(psql(READ_SQL))
    except ValueError:
        raise RetentionError("the database gave no usable answer") from None
    if not isinstance(rows, dict) or not isinstance(rows.get("consents"), list):
        raise RetentionError("the database gave no usable answer")
    return rows


def read_bucket(bucket: Any) -> list[File]:
    return [
        File(b.name, b.size or 0, b.time_created, b)
        for prefix in ("calls/", "sessions/")
        for b in bucket.list_blobs(prefix=prefix)
        if not b.name.endswith("/")
    ]


def read_mirror(root: Path) -> list[File]:
    # An unmounted drive looks like an empty mirror.
    if not (root / "calls").is_dir() or not (root / "sessions").is_dir():
        raise RetentionError("the mirror is not there")
    files = []
    for top in ("calls", "sessions"):
        for path in (root / top).rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            files.append(File(path.relative_to(root).as_posix(), stat.st_size,
                              datetime.fromtimestamp(stat.st_mtime, UTC), path))
    return files


# --- Classify --------------------------------------------------------------


def _group(unit: Unit, versions: dict[str, set[str] | None], policy: Policy,
           v2_exists: bool) -> None:
    """Set the group from the texts that each person accepted; the lowest one
    decides. None: no stored answer. Empty: the last answer is "no"."""
    accepted = {v for found in versions.values() for v in found or ()}
    strange = accepted - policy.consented_versions - policy.older_versions
    if strange:
        unit.group, unit.why = UNKNOWN, "a consent version that this job does not know"
    elif versions and all(versions.values()) and accepted <= policy.consented_versions:
        unit.group, unit.why = CONSENTED, "every person accepted a text that names training"
    elif accepted or set() in versions.values():
        unit.group, unit.why = OLDER, "a person accepted an older text, or none"
    else:
        unit.group, unit.why = NONE, "no stored consent"
        if policy.v2_start:
            if unit.last is None or unit.last >= policy.v2_start:
                unit.group, unit.why = UNKNOWN, "no stored consent, but newer than text v2.0"
        elif v2_exists:
            unit.group, unit.why = UNKNOWN, "no stored consent, and RETENTION_V2_START is not set"


def build_units(rows: dict[str, Any], bucket: Iterable[File], mirror: Iterable[File],
                policy: Policy) -> list[Unit]:
    sessions: dict[str, Unit] = {}
    states: dict[str, str] = {}
    roles: dict[str, set[str]] = defaultdict(lambda: {"caller"})
    for s in rows["sessions"]:
        unit = Unit("session", s["id"], rows={
            "sessions": 1,
            "transcript": rows["utterances"].get(s["id"], 0),
            "recordings": rows["recordings"].get(s["id"], 0),
        })
        unit.seen(_time(s["created_at"]), _time(s["ended_at"]))
        sessions[s["id"]] = unit
        states[s["id"]] = s["state"]
    for p in rows["participants"]:
        sessions[p["session_id"]].seen(_time(p["joined_at"]), _time(p["left_at"]))
        if p["role"] != "agent":
            roles[p["session_id"]].add(p["role"])

    # Answers in order. A last "no" cancels an earlier "yes".
    answers: dict[tuple[str, str], set[str]] = defaultdict(set)
    for c in rows["consents"]:
        who = c.get("role") or "caller" if c.get("session_id") else c.get("identity")
        found = answers[(c.get("session_id") or c.get("call_id") or "", who or "")]
        if c["accepted"]:
            found.add(c["consent_text_version"])
        else:
            found.clear()
    v2_exists = any(c["accepted"] and c["consent_text_version"] in policy.consented_versions
                    for c in rows["consents"])

    meetings: dict[tuple[str, str | None], Unit] = {}
    by_code: dict[str, list[tuple[Unit, datetime | None]]] = defaultdict(list)
    by_person: dict[tuple[str, str], set[str]] = defaultdict(set)
    for m in rows["meetings"]:
        unit = Unit("call", m["call_id"], m["sid"], rows={"call_events": m["n"]},
                    people=set(m["people"]))
        unit.first = _time(m["first"])
        unit.seen(_time(m["last"]))
        by_code[m["call_id"]].append((unit, unit.last))
        meetings[(m["call_id"], m["sid"])] = unit
        for person in m["people"]:
            by_person[(m["call_id"], person)].add(m["sid"] or "")

    stray: dict[tuple[str, str], Unit] = {}

    def unit_of(file: File) -> Unit:
        top, _, rest = file.name.partition("/")
        key, _, name = rest.partition("/")
        if top == "sessions":
            if key in sessions:
                return sessions[key]
            return stray.setdefault((top, key), Unit("session", key))
        name = name.replace("/.", "/").removeprefix(".").removesuffix(".part")
        person = PERSON_FILE.fullmatch(name)
        events = EVENTS_FILE.fullmatch(name)
        sid = events[1] if events else None
        if person:
            found = by_person.get((key, person[1]), set())
            sid = next(iter(found)) if len(found) == 1 else None
        if sid and (key, sid) in meetings:
            return meetings[(key, sid)]
        if not person and not events and OTHER_FILE.fullmatch(name) and file.created:
            # No person or room in the name: only one meeting may fit the time.
            near = [u for u, last in by_code[key] if u.first and last
                    and u.first <= file.created <= last + timedelta(hours=1)]
            if len(near) == 1:
                return near[0]
        # No row for this file. Keep such files of one code together.
        unit = meetings.setdefault((key, None), Unit("call", key))
        if person:
            unit.people.add(person[1])
        elif not events and not OTHER_FILE.fullmatch(name):
            stray[(top, key)] = unit  # a file name that this job does not know
        return unit

    for source, files in (("bucket", bucket), ("mirror", mirror)):
        for file in files:
            unit = unit_of(file)
            getattr(unit, source).append(file)
            unit.seen(file.created)

    purged = set(rows["purged"]) | {k for k, state in states.items() if state == "purged"}
    for key, unit in sessions.items():
        if key in purged:
            unit.group, unit.why = PURGED, "deleted on request"
        elif states[key] == "active":
            unit.group, unit.why = OPEN, "the session is not over"
        else:
            _group(unit, {r: answers.get((key, r)) for r in roles[key]}, policy, v2_exists)
    for (_, key), unit in meetings.items():  # noqa: B007
        _group(unit, {p: answers.get((unit.key, p)) for p in unit.people}, policy, v2_exists)
        if unit.sid is None and unit.group in (CONSENTED, OLDER):
            unit.group, unit.why = UNKNOWN, "files with a stored consent, but with no call log"
        if not CALL_ID.fullmatch(unit.key) or (unit.sid and not SID.fullmatch(unit.sid)):
            unit.group, unit.why = UNKNOWN, "a call code or room id with a strange format"
    for (_, key), unit in stray.items():
        if unit.kind == "session" and key in purged:
            unit.group, unit.why = PURGED, "deleted on request or by this job"
        else:
            unit.group, unit.why = UNKNOWN, "files that belong to no known session or call"
    return [*sessions.values(), *meetings.values(),
            *(u for u in stray.values() if u.kind == "session")]


def decide(units: list[Unit], policy: Policy, holds: list[dict[str, str]], now: datetime) -> None:
    active = {(h["kind"], h["key"]): h for h in holds if date.fromisoformat(h["until"])
              >= now.date()}
    for unit in units:
        hold = active.get((unit.kind, unit.key))
        unit.hold = f"{hold['reason']} (until {hold['until']})" if hold else None
        days = {CONSENTED: policy.consented_days, OLDER: policy.older_days,
                NONE: policy.older_days, PURGED: 0}.get(unit.group)
        if unit.group == PURGED and not unit.bucket and not unit.mirror:
            continue  # only the record of the deletion is left
        if days is None or unit.last is None:
            continue
        unit.due_at = unit.last + timedelta(days=days)
        if unit.due_at > now or unit.hold:
            continue
        permitted = unit.group in (CONSENTED, PURGED) or policy.older_delete
        unit.action = "delete" if permitted else "list"


# --- Holds -----------------------------------------------------------------


def read_holds(path: Path) -> list[dict[str, str]]:
    """The file must exist: a lost file must not end the holds."""
    try:
        holds = json.loads(path.read_text())
        for hold in holds:
            date.fromisoformat(hold["until"])
            if hold["kind"] not in ("session", "call") or not hold["key"] or not hold["reason"]:
                raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise RetentionError(f"cannot read the holds in {path}; "
                             "for a new installation, write [] into it") from None
    return list(holds)


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(text)
    os.replace(tmp, path)


def change_hold(path: Path, args: argparse.Namespace) -> None:
    key = str(uuid.UUID(args.key)) if args.kind == "session" else args.key
    if args.kind == "call" and not CALL_ID.fullmatch(key):
        raise RetentionError("bad call code")
    holds = [h for h in read_holds(path) if (h["kind"], h["key"]) != (args.kind, key)]
    if args.command == "hold":
        holds.append({"kind": args.kind, "key": key, "reason": args.reason,
                      "since": datetime.now(UTC).date().isoformat(),
                      "until": date.fromisoformat(args.until).isoformat()})
    write_private(path, json.dumps(holds, indent=1))


# --- Delete ----------------------------------------------------------------


def _delete_sql(unit: Unit) -> str:
    if unit.kind == "session":
        key = str(uuid.UUID(unit.key))
        return (
            "BEGIN;"
            " INSERT INTO data_purges (session_id, requested_by, objects_deleted,"
            f" utterances_deleted) SELECT s.id, 'retention.py', {len(unit.bucket)},"
            " (SELECT count(*) FROM transcript_utterances WHERE session_id = s.id)"
            f" FROM sessions s WHERE s.id = '{key}' AND s.state <> 'active';"
            f" DELETE FROM media_access WHERE target = 'session/{key}';"
            f" DELETE FROM sessions WHERE id = '{key}' AND state <> 'active';"
            " COMMIT;"
        )
    people = sorted(p for p in unit.people if re.fullmatch(r"[A-Za-z0-9_-]+", p))
    if not CALL_ID.fullmatch(unit.key) or (unit.sid and not SID.fullmatch(unit.sid)):
        raise RetentionError("bad call code or room id")
    room = f"= '{unit.sid}'" if unit.sid else "IS NULL"
    sql = f"BEGIN; DELETE FROM call_events WHERE call_id = '{unit.key}' AND room_sid {room};"
    if people:
        names = ", ".join(f"'{p}'" for p in people)
        # Before migration 0009, open calls have no consent rows.
        sql += (" DO $$ BEGIN IF EXISTS (SELECT 1 FROM information_schema.columns WHERE"
                " table_name = 'consent_events' AND column_name = 'call_id') THEN"
                f" DELETE FROM consent_events WHERE call_id = '{unit.key}'"
                f" AND identity IN ({names}); END IF; END $$;")
    return (sql + f" DELETE FROM media_access WHERE target = 'call/{unit.key}' AND NOT EXISTS"
            f" (SELECT 1 FROM call_events WHERE call_id = '{unit.key}'); COMMIT;")


def delete_unit(unit: Unit, bucket: Any, mirror_root: Path, psql: Callable[[str], str]) -> None:
    """Files first: the rows say what the files are. After an error, the next run
    can still classify the rest and delete it."""
    for file in unit.bucket:
        # A file that changed after the read is not deleted.
        file.ref.delete(if_generation_match=file.ref.generation)
    for file in unit.mirror:
        file.ref.unlink(missing_ok=True)
        for parent in file.ref.parents:
            if parent.parent == mirror_root or any(parent.iterdir()):
                break
            parent.rmdir()
    if unit.rows and unit.group != PURGED:
        psql(_delete_sql(unit))


def check_deletion(units: list[Unit], policy: Policy) -> list[Unit]:
    if not policy.delete_enabled:
        raise RetentionError("deletion is off (RETENTION_DELETE_ENABLED)")
    if policy.older_delete and policy.v2_start is None:
        raise RetentionError("RETENTION_OLDER_DELETE needs RETENTION_V2_START")
    due = [u for u in units if u.action == "delete"]
    if len(due) > policy.max_deletions:
        raise RetentionError(f"{len(due)} units are due, but the limit is "
                             f"{policy.max_deletions} for one run: nothing deleted")
    return due


# --- Report ----------------------------------------------------------------


def rule_loss(units: list[Unit], policy: Policy) -> datetime | None:
    """When the bucket rule deletes the first session file under the new text."""
    if not policy.bucket_rule_days:
        return None
    times = [f.created for u in units if u.kind == "session" and u.group == CONSENTED
             for f in u.bucket if f.created]
    return min(times) + timedelta(days=policy.bucket_rule_days) if times else None


def summary(units: list[Unit], policy: Policy) -> dict[str, Any]:
    """Counts only: no codes, ids or names (this goes to the journal)."""
    table: dict[str, dict[str, Any]] = {}
    for unit in units:
        row = table.setdefault(f"{unit.kind} {unit.group} {unit.action}", Counter())
        row["units"] += 1
        for source in ("bucket", "mirror"):
            row[f"{source}_files"] += len(getattr(unit, source))
            row[f"{source}_bytes"] += sum(f.size for f in getattr(unit, source))
        for name, n in unit.rows.items():
            row[f"rows_{name}"] += n
        row["held"] += bool(unit.hold)
    loss = rule_loss(units, policy)
    return {"groups": {k: dict(v) for k, v in sorted(table.items())},
            "first_consented_file_lost_by_bucket_rule": loss.isoformat() if loss else None}


def full_list(units: list[Unit], policy: Policy, now: datetime) -> str:
    def when(value: datetime | None) -> str | None:
        return value.isoformat(timespec="seconds") if value else None

    return json.dumps({
        "time": when(now),
        "summary": summary(units, policy),
        "units": [{
            "kind": u.kind, "key": u.key, "room_sid": u.sid, "group": u.group, "why": u.why,
            "last": when(u.last), "due_at": when(u.due_at), "action": u.action, "hold": u.hold,
            "rows": u.rows,
            "bucket": [[f.name, f.size, when(f.created)] for f in u.bucket],
            "mirror": [[f.name, f.size, when(f.created)] for f in u.mirror],
        } for u in units],
    }, indent=1)


def run(*, policy: Policy, bucket: Any, mirror_root: Path, psql: Callable[[str], str],
        state: Path, delete: bool, now: datetime | None = None) -> dict[str, Any]:
    """One complete run. Raises before the first deletion if a source fails."""
    now = now or datetime.now(UTC)
    holds = read_holds(state / "holds.json")
    # The files before the rows: a call that starts between the reads has rows,
    # and it is too new to be due.
    in_bucket, in_mirror = read_bucket(bucket), read_mirror(mirror_root)
    units = build_units(read_rows(psql), in_bucket, in_mirror, policy)
    decide(units, policy, holds, now)
    due = check_deletion(units, policy) if delete else []
    name = f"{'delete' if delete else 'dry-run'}-{now:%Y%m%dT%H%M%SZ}.json"
    write_private(state / name, full_list(units, policy, now))
    # The lists hold call codes: do not keep them without a limit.
    for old in sorted(state.glob("dry-run-*.json"))[:-30]:
        old.unlink()
    for unit in due:
        delete_unit(unit, bucket, mirror_root, psql)
    result = summary(units, policy)
    result.update(mode="delete" if delete else "dry run", deleted_units=len(due),
                  list=str(state / name))
    return result


# --- Command line ----------------------------------------------------------


def _sync_module() -> Any:
    spec = importlib.util.spec_from_file_location("sync_recordings", HERE / "sync-recordings.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def production_psql(sql: str) -> str:
    proc = subprocess.run(
        ["ssh", "-i", str(KEY), "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", HOST,
         "docker exec -i remote-support-postgres-1 psql -U rs -d remote_support"
         " -v ON_ERROR_STOP=1 -qAt"],
        input=sql, capture_output=True, text=True, check=False, timeout=300)
    if proc.returncode != 0:
        raise RetentionError("the database is not reachable or refused the command")
    return proc.stdout.strip()


def _alarm(text: str) -> None:
    subprocess.run(["wl", "send", "--as", "rs-retention@gx10-645d",
                    os.environ.get("ALARM_TO", "ci-remotesupportlivekit@gx10-645d"),
                    f"Retention job (#2642): {text}"], check=False, timeout=60)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--delete", action="store_true", help="delete (default: only list)")
    ap.add_argument("--state", type=Path, default=DEFAULT_STATE, help="private folder")
    ap.add_argument("--alarm", action="store_true", help="send problems to the worklog")
    commands = ap.add_subparsers(dest="command")
    for name in ("hold", "unhold"):
        sub = commands.add_parser(name)
        sub.add_argument("kind", choices=("session", "call"))
        sub.add_argument("key")
        if name == "hold":
            sub.add_argument("--reason", required=True)
            sub.add_argument("--until", required=True, help="last day, YYYY-MM-DD")
    args = ap.parse_args()

    try:
        if args.command:
            change_hold(args.state / "holds.json", args)
            return 0
        from google.cloud import storage

        sync = _sync_module()
        try:
            env = {**sync._load_env(), **os.environ}
        except FileNotFoundError:
            raise RetentionError("no backend/.env next to this script. Run it from the checkout "
                                 "that has the bucket credentials (rs-retention.service)") from None
        policy = Policy.from_env(env)
        client = storage.Client.from_service_account_info(
            json.loads(base64.b64decode(env["GCP_CREDENTIALS_B64"])))
        result = run(policy=policy, bucket=client.bucket(env["GCS_BUCKET"]),
                     mirror_root=sync.DEFAULT_DEST, psql=production_psql, state=args.state,
                     delete=args.delete)
    except Exception as exc:  # noqa: BLE001 -- any problem ends the run
        # Only our own messages: others can name a file or a call.
        text = str(exc) if isinstance(exc, RetentionError) else type(exc).__name__
        print(f"stopped: {text}", file=sys.stderr)
        if args.alarm:
            _alarm(f"The run stopped: {text}.")
        return 1
    print(json.dumps(result, indent=1))
    loss = result["first_consented_file_lost_by_bucket_rule"]
    if args.alarm and loss and _time(loss) - datetime.now(UTC) < timedelta(days=14):  # type: ignore[operator]
        _alarm(f"The bucket rule deletes the first v2.0 session file at {loss}. Change the rule "
               "at least 2 days before (docs/08-security-compliance.md).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
