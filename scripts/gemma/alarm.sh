#!/usr/bin/env bash
# Alarm when Gemma does not answer the production server (#2634).
#
# It asks for a real answer of one token FROM THE SERVER, through the tunnel, as
# the agent does. Thus it finds a fault of Gemma, the tunnel, the key and the
# network. rs-gemma-alarm.timer runs it (testmode.sh live on).
# The alarm is a worklog message. It repeats every 6 hours, and a message says
# when Gemma answers again.
#
# It runs on gx10 and writes the time of its last check to a file. When all of
# gx10 is off, alarm-remote.sh on another machine gives the alarm.
set -uo pipefail
HOST=${DEPLOY_USER:-johnny_lgitech_net}@${DEPLOY_HOST:-35.253.224.64}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
SOCK=/var/lib/gemma-tunnel/${GEMMA_TUNNEL_NAME:-live}/llm.sock
SAVED=/home/${DEPLOY_USER:-johnny_lgitech_net}/remote-support/gemma.saved-env
KEY_FILE=${GEMMA_HOME:-$HOME/rs-gemma}/api-key.env
STATE=${ALARM_STATE:-$HOME/.local/state/rs-gemma-alarm}
MODE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rs-gemma-mode.state
HEARTBEAT=${ALARM_HEARTBEAT:-$HOME/.local/state/rs-gemma-heartbeat}
TO=${ALARM_TO:-ci-remotesupportlivekit@gx10-645d}

# The key goes through stdin on both sides, so ps does not show it.
answers() {
  ( # shellcheck source=/dev/null
    source "$KEY_FILE"; printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" ) |
    ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 "$HOST" "sudo curl -fsS -m 10 -o /dev/null -K - \
      --unix-socket '$SOCK' -H 'Content-Type: application/json' \
      -d '{\"model\":\"gemma\",\"max_tokens\":1,\"messages\":[{\"role\":\"user\",\"content\":\"Say OK.\"}]}' \
      http://gemma/v1/chat/completions" 2>/dev/null
}
send() { ${ALARM_CMD:-wl send --as rs-gemma-alarm@gx10-645d} "$TO" "$1"; }

mkdir -p "$(dirname "$HEARTBEAT")"
case $(cat "$MODE" 2>/dev/null) in
  paused*) echo "paused $(date +%s)" >"$HEARTBEAT"; echo "agreed window, no check"; exit 0 ;;
esac
for try in 1 2 3; do
  if answers; then
    if [ -e "$STATE" ]; then send "Gemma answers the production server again (#2634)." && rm -f "$STATE"; fi
    echo "ok $(date +%s)" >"$HEARTBEAT"; echo ok; exit 0
  fi
  [ "$try" = 3 ] || sleep "${RETRY_SECONDS:-20}"
done
# golive.sh keeps this file while production uses Gemma.
used=$(ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 "$HOST" \
  "[ -e '$SAVED' ] && echo yes || echo no" 2>/dev/null) || used=unknown
case $used in
  yes) title="Alarm" effect="Callers hear that the AI is not available." ;;
  no) title="TEST, no action necessary" effect="Production does not use Gemma, so this has no effect on callers." ;;
  *) title="Alarm" effect="The check can not reach the production server, so the effect on callers is not known." ;;
esac
echo "fail $(date +%s)" >"$HEARTBEAT"
reason="state on gx10: $(cat "$MODE" 2>/dev/null || echo unknown)"
echo "ALARM: no answer ($reason)" >&2
if [ -z "$(find "$STATE" -mmin -360 2>/dev/null)" ]; then
  send "$title: Gemma does not answer the production server ($reason). $effect Check: scripts/gemma/testmode.sh status. Guide: docs/14-gemma.md (#2634)." &&
    mkdir -p "$(dirname "$STATE")" && touch "$STATE"
fi
exit 1
