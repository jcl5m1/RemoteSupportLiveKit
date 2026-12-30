#!/usr/bin/env bash
# Alarm when the newest production database backup is too old (#2633).
# Runs on gx10 from a systemd user timer (install.sh check). The alarm is a
# worklog message (`wl send`); it repeats at most once per day.
#   MAX_AGE_HOURS (26), ALARM_TO (ci-remotesupportlivekit@gx10-645d), ALARM_CMD (wl send --as rs-db-backup@gx10-645d)
set -uo pipefail
HOST=${DEPLOY_USER:-johnny_lgitech_net}@${DEPLOY_HOST:-35.253.224.64}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
MAX=$((${MAX_AGE_HOURS:-26} * 3600))
STATE=${STATE_FILE:-$HOME/.local/state/rs-db-backup-alarm}
AGE_CMD=${AGE_CMD:-ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=20 $HOST sudo /usr/local/sbin/rs-db-backup age}

problem=""
for try in 1 2 3; do
  if out=$($AGE_CMD 2>/dev/null) && [[ $out =~ ^(-?[0-9]+)\ (-?[0-9]+)$ ]]; then
    problem=""
    vm=${BASH_REMATCH[1]} remote=${BASH_REMATCH[2]}
    for pair in "VM:$vm" "bucket:$remote"; do
      a=${pair#*:}
      if [ "$a" -lt 0 ]; then problem+="There is no backup in the ${pair%%:*}. "
      elif [ "$a" -gt "$MAX" ]; then problem+="The newest backup in the ${pair%%:*} is $((a / 3600)) hours old. "; fi
    done
    break
  fi
  problem="The check could not read the backup age from the production VM. "
  [ "$try" = 3 ] || sleep "${RETRY_SECONDS:-60}"
done

if [ -z "$problem" ]; then
  rm -f "$STATE"; echo "ok: vm ${vm}s, bucket ${remote}s"; exit 0
fi
echo "ALARM: $problem" >&2
if [ -n "$(find "$STATE" -mmin -1440 2>/dev/null)" ]; then exit 1; fi
if ${ALARM_CMD:-wl send --as rs-db-backup@gx10-645d} "${ALARM_TO:-ci-remotesupportlivekit@gx10-645d}" \
  "Alarm: production database backup (#2633). ${problem}Runbook: docs/runbooks/database-backup.md"; then
  mkdir -p "$(dirname "$STATE")"; touch "$STATE"
fi
exit 1
