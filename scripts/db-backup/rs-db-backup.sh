#!/usr/bin/env bash
# Back up the production Postgres database (#2633). Runs on the VM.
#
#   rs-db-backup.sh backup [LABEL]   dump, check, copy to the bucket, prune (default: daily)
#   rs-db-backup.sh age              age in seconds of the newest copy: "<vm> <bucket>"
#   rs-db-backup.sh restore-test     restore the newest bucket copy into a temporary
#                                    container and compare it with the live database
#
# Dumps hold transcripts: mode 600, private bucket, deleted after KEEP_DAYS.
# The bucket copy uses the credentials of the running backend container; the VM
# service account itself can only read. Installed by install.sh; restore steps:
# docs/runbooks/database-backup.md.
set -euo pipefail
umask 077

DEPLOY_DIR=${DEPLOY_DIR:-/home/johnny_lgitech_net/remote-support}
DIR=${BACKUP_DIR:-$DEPLOY_DIR/db-backups}
PG=${PG_CONTAINER:-remote-support-postgres-1}
BACKEND=${BACKEND_CONTAINER:-remote-support-backend-1}
PGUSER_=${BACKUP_PGUSER:-rs}
PGDB=${BACKUP_PGDB:-remote_support}
KEEP_DAYS=${KEEP_DAYS:-14}
PREFIX=${BACKUP_PREFIX:-db-backups/}

# bucket ACTION [NAME]: put (dump on stdin) | age | get (dump on stdout) | prune
bucket() {
  docker exec -i "$BACKEND" python -c '
import base64, json, os, sys
from datetime import UTC, datetime, timedelta
from google.cloud import storage
action, prefix, arg = sys.argv[1:4]
info = json.loads(base64.b64decode(os.environ["GCP_CREDENTIALS_B64"]))
client = storage.Client.from_service_account_info(info)
bucket = client.bucket(os.environ["GCS_BUCKET"])
now = datetime.now(UTC)
def dumps():
    found = [b for b in client.list_blobs(bucket, prefix=prefix) if b.name.endswith(".dump")]
    return sorted(found, key=lambda b: b.time_created)
if action == "put":
    data = sys.stdin.buffer.read()
    blob = bucket.blob(prefix + arg)
    blob.upload_from_string(data, content_type="application/octet-stream",
                            checksum="md5", if_generation_match=0)
    blob.reload()
    if blob.size != len(data) or not data:
        sys.exit("bucket copy has the wrong size")
elif action == "age":
    found = dumps()
    print(int((now - found[-1].time_created).total_seconds()) if found else -1)
elif action == "get":
    sys.stdout.buffer.write(dumps()[-1].download_as_bytes(checksum="md5"))
elif action == "prune":
    # Never delete the newest dump.
    for blob in dumps()[:-1]:
        if now - blob.time_created > timedelta(days=int(arg)):
            blob.delete()
' "$1" "$PREFIX" "${2:-}"
}

newest() { find "$DIR" -maxdepth 1 -name '*.dump' -printf '%T@ %p\n' | sort -n | tail -1 | cut -d' ' -f2-; }

backup() {
  local label=${1:-daily} name tmp
  case "$label" in *[!A-Za-z0-9_-]*) echo "bad label" >&2; exit 2 ;; esac
  name="$label-$(date -u +%Y%m%dT%H%M%SZ).dump"
  mkdir -p "$DIR"; chmod 700 "$DIR"
  tmp="$DIR/.$name.part"
  # shellcheck disable=SC2064
  trap "rm -f '$tmp'" EXIT
  docker exec "$PG" pg_dump -U "$PGUSER_" -Fc "$PGDB" >"$tmp"
  # A cut-off dump has no readable table of contents.
  # (No `grep -q`: it closes the pipe early, and pipefail then reports an error.)
  docker exec -i "$PG" pg_restore --list <"$tmp" | grep 'TABLE DATA public alembic_version' >/dev/null
  chown --reference="$DIR" "$tmp" 2>/dev/null || true
  mv "$tmp" "$DIR/$name"
  echo "dump: $DIR/$name ($(stat -c %s "$DIR/$name") bytes)"
  bucket put "$name" <"$DIR/$name"
  echo "bucket copy: $PREFIX$name"
  # Prune only after a complete new backup, so a broken job never empties the set.
  bucket prune "$KEEP_DAYS"
  # All files: dumps that somebody made by hand hold the same private data.
  find "$DIR" -maxdepth 1 -type f ! -name "$name" -mmin +$((KEEP_DAYS * 1440)) -delete
}

age() {
  local f vm=-1
  f=$(newest)
  [ -z "$f" ] || vm=$(($(date +%s) - $(stat -c %Y "$f")))
  echo "$vm $(bucket age)"
}

# Row count of every table, plus the Alembic version. rate_limits changes all the time.
counts() { # psql command...
  "$@" -At <<'SQL'
SELECT format('SELECT %L, count(*) FROM %I;', tablename, tablename)
FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'rate_limits' ORDER BY tablename
\gexec
SELECT 'alembic', version_num FROM alembic_version;
SQL
}

restore_test() {
  local c=rs-restore-test-$$ image work ok=1
  image=$(docker inspect -f '{{.Config.Image}}' "$PG")
  work=$(mktemp -d "$DIR/.restore-XXXXXX")
  # shellcheck disable=SC2064
  trap "docker rm -fv $c >/dev/null 2>&1 || true; rm -rf '$work'" EXIT
  bucket get >"$work/dump"
  docker run -d --name "$c" --network none --memory 384m --cpus 1 \
    -e POSTGRES_USER="$PGUSER_" -e POSTGRES_DB="$PGDB" -e POSTGRES_HOST_AUTH_METHOD=trust \
    "$image" >/dev/null
  # The image starts a temporary server first; only the final one listens on TCP.
  for _ in $(seq 1 60); do
    docker exec "$c" pg_isready -q -h 127.0.0.1 -U "$PGUSER_" -d "$PGDB" && break
    sleep 1
  done
  docker exec -i "$c" pg_restore -U "$PGUSER_" -d "$PGDB" --exit-on-error <"$work/dump"
  counts docker exec -i "$c" psql -U "$PGUSER_" -d "$PGDB" -q >"$work/restored"
  counts docker exec -i "$PG" psql -U "$PGUSER_" -d "$PGDB" -q >"$work/live"
  [ -s "$work/restored" ] || ok=0
  diff "$work/live" "$work/restored" || ok=0
  cat "$work/restored"
  [ "$ok" = 1 ] || { echo "restore test: DIFFERENT from the live database (< live, > restored)" >&2; exit 1; }
  echo "restore test: OK, same as the live database"
}

case "${1:-backup}" in
  backup) backup "${2:-daily}" ;;
  age) age ;;
  restore-test) restore_test ;;
  *) echo "usage: $0 backup [LABEL] | age | restore-test" >&2; exit 2 ;;
esac
