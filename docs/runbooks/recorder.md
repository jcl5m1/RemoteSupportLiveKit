# Runbook: our own call recorder (#2635)

Design: [06](../06-recording-transcripts.md). All commands run from the
repository on gx10. Take `wl lease rs-prod-deploy` before a change.

| Task | Command |
|---|---|
| Deploy the recorder | `scripts/deploy-recorder-gcp.sh` |
| Show the mode | `scripts/deploy-recorder-gcp.sh mode` |
| Both record (comparison) | `scripts/deploy-recorder-gcp.sh mode both` |
| Only our recorder, LiveKit as the fallback | `scripts/deploy-recorder-gcp.sh mode own` |
| **Go back to LiveKit** | `scripts/deploy-recorder-gcp.sh mode cloud` |

A change of the mode restarts the backend (about 10 s) and refuses while a call
is active.

On the VM (`~/remote-support`):

- Log: `sudo docker logs --since 1h remote-support-recorder-1`. Each call has
  `joined`, `left` and `finished ... files=n`.
- Files that wait: `sudo docker exec remote-support-recorder-1 du -sh /data/spool`.
  This is about 0 when no call is active.
- Stop it: `sudo docker stop remote-support-recorder-1`. In mode `own`, LiveKit
  egress then takes over after 6 to 10 s.
- Older version: `sudo docker tag <image>:rollback <image>:latest`, then
  `sudo docker compose -f docker-compose.prod.yml -f docker-compose.recorder.yml up -d --no-deps recorder`.

## Failures

The page `/support-web/failures/` shows "Own recorder failed" with a code:

| Code | Meaning | Action |
|---|---|---|
| `no_confirmation` | no frame of the person came to the disk in 6 s | read the recorder log: is it running, can it join? |
| `stopped` | the recorder stopped in the call | look for a restart: `sudo docker ps` |
| `disk_full` | a disk limit is reached | free disk space; check why files wait |

`not finished, will try again` in the log: the upload or `mux.py` failed. The
recorder tries again every minute for 48 hours.
