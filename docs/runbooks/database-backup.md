# Runbook: Database Backup and Restore

## What exists

- **Daily backup:** the timer `rs-db-backup.timer` on the production VM runs at
  09:15 UTC. It makes a `pg_dump` (custom format).
- **Backup before a deploy:** `scripts/deploy-backend-gcp.sh backend` makes a
  dump before it starts the new backend, because the backend runs the
  migrations at its start. A failed backup stops the deploy. `DB_BACKUP=0`
  skips the backup.
- **Two copies:** `~/remote-support/db-backups/` on the VM (mode 600), and
  `db-backups/` in the private recordings bucket. The bucket copy uses the
  storage credentials of the running backend container.
- **Retention:** 14 days for both copies. The job deletes old dumps only after
  a new backup is complete.
- **Alarm:** `rs-db-backup-check.timer` on gx10 checks every 4 hours. It sends
  a worklog message when a copy is older than 26 hours, or when it cannot read
  the age. While gx10 is down, there is no alarm.

The dumps contain transcripts and names. Do not copy them to another machine,
and do not make them public.

## Install

```bash
scripts/db-backup/install.sh vm      # production VM; restarts no container
scripts/db-backup/install.sh check   # gx10
```

## Check

On the VM:

```bash
sudo rs-db-backup age            # seconds since the newest copy: VM, bucket
sudo rs-db-backup backup manual  # make a backup now
sudo rs-db-backup restore-test   # restore the newest bucket copy into a temporary container
journalctl -u rs-db-backup.service -n 50
```

`restore-test` compares the row count of each table and the Alembic version
with the live database. It reports a difference if data changed after the dump,
so make a backup immediately before it. It deletes its container and volume.

## Restore production

This replaces all data in the production database. People in a call are cut off.

1. Stop the backend and the agent, so that nothing writes:
   ```bash
   cd ~/remote-support
   sudo docker compose -f docker-compose.prod.yml stop agent backend
   ```
2. Save the present state, if Postgres still answers. Save the list of purges too:
   ```bash
   umask 077
   PG=remote-support-postgres-1
   sudo docker exec $PG pg_dump -U rs -Fc remote_support > db-backups/before-restore-$(date -u +%Y%m%dT%H%M%SZ).dump
   sudo docker exec $PG psql -U rs -d remote_support -At \
     -c "SELECT DISTINCT session_id FROM data_purges" > db-backups/purged-sessions.txt
   ```
3. Select the dump: `ls -lt db-backups/`. If the VM copy is lost, download the
   object from `db-backups/` in the bucket (Google Cloud console, Cloud Storage).
4. Restore it into a new, empty database, then exchange the names:
   ```bash
   DUMP=db-backups/daily-....dump
   sudo docker exec $PG createdb -U rs remote_support_new
   sudo docker exec -i $PG pg_restore -U rs -d remote_support_new --exit-on-error < "$DUMP"
   sudo docker exec $PG psql -U rs -d postgres \
     -c "ALTER DATABASE remote_support RENAME TO remote_support_old" \
     -c "ALTER DATABASE remote_support_new RENAME TO remote_support"
   ```
5. If you go back to an older migration, also start the matching backend image
   (`backend:rollback`). A newer backend migrates the database at its start.
6. Start the services and check them:
   ```bash
   sudo docker compose -f docker-compose.prod.yml start backend agent
   curl -fsS https://remotesupport.lgitech.net/healthz
   ```
7. **Purge again.** The dump can contain sessions that were purged after it was
   made. For each id in `purged-sessions.txt` whose session is not `purged` in the
   restored database, call `DELETE /v1/sessions/{id}/data` as an admin.
8. When all is correct, drop `remote_support_old`, and delete the
   `before-restore-*` dump and `purged-sessions.txt`.

## Purged sessions

`DELETE /v1/sessions/{id}/data` removes a session from the live database and the
media from the bucket. It does not change the backups. The data disappears from
them after at most 14 days, when the last older dump is deleted. If a person
must have the data deleted at once, make a new backup after the purge. Then
delete all older dumps on the VM and in `db-backups/` in the bucket.
