#!/usr/bin/env bash
# Alarm when all of gx10 is off, or when its own alarm does not run (#2634).
# Runs on ANOTHER machine (28palomas-rtx3090) from a systemd user timer.
#
#   alarm-remote.sh install HOST    from gx10: copy this script to HOST, start the timer
#   alarm-remote.sh remove HOST
#   alarm-remote.sh check           one check (the timer calls this)
#
# alarm.sh on gx10 writes "ok|fail|paused TIME" every 3 minutes. Here we only read
# that file through SSH. No answer, no file, or an old time: alarm through the
# worklog of this machine. "fail" is not repeated here: gx10 sends that itself.
set -uo pipefail
GX10=${GX10_HOST:-gx10-645d}
FILE=${GX10_HEARTBEAT:-.local/state/rs-gemma-heartbeat}
MAX_AGE=${MAX_AGE_SECONDS:-900}
STATE=${ALARM_STATE:-$HOME/.local/state/rs-gemma-remote-alarm}
TO=${ALARM_TO:-ci-remotesupportlivekit@gx10-645d harness-2@28palomas-rtx3090}
WL=${WL:-$HOME/github/jcl5m1/discord_agent/bin/wl}

send() {
  local to rc=1
  for to in $TO; do ${ALARM_CMD:-$WL send --as rs-gemma-alarm@28palomas-rtx3090} "$to" "$1" && rc=0; done
  return $rc
}

check() {
  local problem="" line="" at try
  for try in 1 2 3; do
    problem=""
    if line=$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$GX10" "cat '$FILE'" 2>/dev/null); then
      at=${line##* }
      case $at in ''|*[!0-9]*) at=0 ;; esac
      [ $(($(date +%s) - at)) -le "$MAX_AGE" ] ||
        problem="gx10 answers, but its check of Gemma did not run for $((MAX_AGE / 60)) minutes"
    else
      problem="gx10 does not answer, or live mode is off there"
    fi
    [ -z "$problem" ] && break
    [ "$try" = 3 ] || sleep "${RETRY_SECONDS:-30}"
  done
  if [ -z "$problem" ]; then
    if [ -e "$STATE" ]; then send "gx10 and its check of Gemma are good again (#2634)." && rm -f "$STATE"; fi
    echo "ok: $line"; return 0
  fi
  echo "ALARM: $problem" >&2
  if [ -z "$(find "$STATE" -mmin -360 2>/dev/null)" ]; then
    send "Alarm from 28palomas: $problem. While production uses Gemma, callers hear that the AI is not available; a person can still help. Guide: docs/14-gemma.md (#2634)." &&
      mkdir -p "$(dirname "$STATE")" && touch "$STATE"
  fi
  return 1
}

case "${1:-}" in
  check) check ;;
  install)
    host=${2:?give the host}
    # shellcheck disable=SC2088  # the tilde is for the other machine
    ssh -o BatchMode=yes "$host" 'mkdir -p ~/.local/bin ~/.config/systemd/user' &&
      scp -q "$0" "$host:.local/bin/rs-gemma-remote-alarm.sh" || exit 1
    ssh -o BatchMode=yes "$host" bash -s <<'EOF'
set -e
chmod 755 ~/.local/bin/rs-gemma-remote-alarm.sh
cat >~/.config/systemd/user/rs-gemma-remote-alarm.service <<'U'
[Unit]
Description=Alarm when gx10 or its check of Gemma is off (RemoteSupport #2634)

[Service]
Type=oneshot
ExecStart=%h/.local/bin/rs-gemma-remote-alarm.sh check
SuccessExitStatus=1
U
cat >~/.config/systemd/user/rs-gemma-remote-alarm.timer <<'U'
[Unit]
Description=Check gx10 every 5 minutes (RemoteSupport #2634)

[Timer]
OnActiveSec=10min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
U
systemctl --user daemon-reload
systemctl --user enable --now rs-gemma-remote-alarm.timer
systemctl --user is-active rs-gemma-remote-alarm.timer
EOF
    ;;
  remove)
    ssh -o BatchMode=yes "${2:?give the host}" bash -s <<'EOF'
systemctl --user disable --now rs-gemma-remote-alarm.timer
systemctl --user stop rs-gemma-remote-alarm.service
rm -f ~/.config/systemd/user/rs-gemma-remote-alarm.service ~/.config/systemd/user/rs-gemma-remote-alarm.timer
rm -f ~/.local/bin/rs-gemma-remote-alarm.sh ~/.local/state/rs-gemma-remote-alarm
systemctl --user daemon-reload
EOF
    ;;
  *) sed -n '2,12p' "$0"; exit 2 ;;
esac
