#!/usr/bin/env python3
"""Delete all data that we store of one production call (#2628).

Removes the database rows, the files in the storage bucket and the local mirror
(scripts/sync-recordings.py). The default only shows what
it would delete. Run it on gx10 with the backend venv:

  backend/.venv/bin/python scripts/delete-call-data.py --session <id> [--yes]
  backend/.venv/bin/python scripts/delete-call-data.py --call <code> [--yes]

It cannot delete: earlier database backups on the server (it lists them), soft-
deleted objects that the bucket may keep for some days, data at LiveKit, and
files that a person downloaded.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

HOST = "johnny_lgitech_net@35.253.224.64"
KEY = Path.home() / ".ssh/google_compute_engine"
SYNC_UNIT = "remote-support-recordings-sync.service"
CALL_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]")


def _sync_module():
    path = Path(__file__).with_name("sync-recordings.py")
    spec = importlib.util.spec_from_file_location("sync_recordings", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def target(session: str | None, call: str | None) -> tuple[str, str]:
    """(storage prefix, SQL condition key). Strict formats: the value goes into
    SQL, a path and an object prefix."""
    if session:
        return f"sessions/{uuid.UUID(session)}/", str(uuid.UUID(session))
    if not call or not CALL_ID.fullmatch(call):
        raise ValueError("bad call code")
    return f"calls/{call}/", call


def remote(command: str, stdin: str = "") -> str:
    proc = subprocess.run(["ssh", "-i", str(KEY), "-o", "BatchMode=yes", HOST, command],
                          input=stdin, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(f"server: {proc.stderr.strip()[:300]}")
    return proc.stdout.strip()


def psql(sql: str) -> str:
    return remote("docker exec -i remote-support-postgres-1 psql -U rs -d remote_support "
                  "-v ON_ERROR_STOP=1 -qAt", sql)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--session", help="support session id")
    which.add_argument("--call", help="open call code")
    ap.add_argument("--yes", action="store_true", help="delete (default: only show)")
    args = ap.parse_args()
    prefix, key = target(args.session, args.call)

    from google.cloud import storage

    sync = _sync_module()
    env = sync._load_env()
    info = json.loads(base64.b64decode(env["GCP_CREDENTIALS_B64"]))
    client = storage.Client.from_service_account_info(info)
    bucket = env["GCS_BUCKET"]
    mirror = sync.DEFAULT_DEST / prefix

    if args.session:
        rows = psql(f"SELECT state FROM sessions WHERE id = '{key}'")
        if rows in ("active", "pending"):
            raise SystemExit("the session is not over: end the call first")
        count = f"{'1' if rows else 'no'} session with its transcript, recordings and failures"
        # The data_purges row says that the session was deleted; it has no content.
        delete = (f"DELETE FROM sessions WHERE id = '{key}';"
                  f" INSERT INTO data_purges (session_id, requested_by, objects_deleted,"
                  f" utterances_deleted) VALUES ('{key}', 'delete-call-data.py', 0, 0);"
                  f" DELETE FROM media_access WHERE target = 'session/{key}';")
    else:
        count = psql(f"SELECT count(*) FROM call_events WHERE call_id = '{key}'") + " call events"
        delete = (f"DELETE FROM call_events WHERE call_id = '{key}';"
                  f" DELETE FROM consent_events WHERE call_id = '{key}';"
                  f" DELETE FROM consent_events WHERE call_id = '{key}';"
                  f" DELETE FROM media_access WHERE target = 'call/{key}';")
    blobs = list(client.list_blobs(bucket, prefix=prefix))
    copies = [p for p in mirror.rglob("*") if p.is_file()] if mirror.is_dir() else []
    print(f"storage: {len(blobs)} file(s)\nlocal mirror: {len(copies)} file(s)\ndatabase: {count}")
    if not args.yes:
        print("nothing deleted (add --yes)")
        return 0

    # Rows first, so that no late export writes the files again.
    psql(f"BEGIN; {delete} COMMIT; VACUUM sessions, transcript_utterances, call_events;")
    for _ in range(2):
        for blob in client.list_blobs(bucket, prefix=prefix):
            blob.delete()
        # A mirror run that is in progress may still write a copy.
        while subprocess.run(["systemctl", "--user", "show", "-P", "ActiveState", SYNC_UNIT],
                             capture_output=True, text=True,
                             check=False).stdout.strip() in ("active", "activating"):
            time.sleep(2)
        if mirror.is_dir():
            shutil.rmtree(mirror)
    left = len(list(client.list_blobs(bucket, prefix=prefix)))
    print(f"deleted; {left} file(s) left in storage, mirror gone: {not mirror.exists()}")
    backups = remote("ls /home/johnny_lgitech_net/remote-support/db-backups 2>/dev/null || true")
    if backups:
        print("database backups on the server can still have the rows:\n  "
              + backups.replace("\n", "\n  "))
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
