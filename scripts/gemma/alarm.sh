#!/usr/bin/env bash
# Alarm when Gemma does not answer the production server (#2634).
#
# It asks FROM THE SERVER, through the tunnel, as the agent does.
# rs-gemma-alarm.timer runs it every 3 minutes (testmode.sh live on).
# Most checks use /health: it finds a fault of Gemma, the tunnel and the network, and
# it is no use of the model. A real answer stops lower GPU jobs for about 75 s (#2807),
# so only every fifth check asks for one. It also finds a wrong key and a slow or hung
# model. After a slow or failed check, each check asks for a real answer.
# The alarm is a worklog message. It repeats every 6 hours, and a message says
# when Gemma answers again.
#
# Two more alarms (#2789):
# - Slow: the answer of 24 tokens (about the plan and the first words of a real
#   answer) needs more than SLOW_SECONDS, SLOW_CHECKS times in a row. After the first
#   slow answer, the same check asks again at once. The alarm names the other GPU jobs. A check does not count when Gemma had other requests
#   and there is no call: those are our own tests.
# - Gap: the tunnel was down for GAP_SECONDS or more between two checks.
#   testmode.sh and tunnel.sh write the times to tunnel.log.
#
# It runs on gx10 and writes the time of its last check to a file. When all of
# gx10 is off, alarm-remote.sh on another machine gives the alarm.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
HOST=${DEPLOY_USER:-johnny_lgitech_net}@${DEPLOY_HOST:-35.253.224.64}
KEY=${DEPLOY_KEY:-$HOME/.ssh/google_compute_engine}
SOCK=/var/lib/gemma-tunnel/${GEMMA_TUNNEL_NAME:-live}/llm.sock
SAVED=/home/${DEPLOY_USER:-johnny_lgitech_net}/remote-support/gemma.saved-env
KEY_FILE=${GEMMA_HOME:-$HOME/rs-gemma}/api-key.env
STATE=${ALARM_STATE:-$HOME/.local/state/rs-gemma-alarm}
MODE=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/rs-gemma-mode.state
HEARTBEAT=${ALARM_HEARTBEAT:-$HOME/.local/state/rs-gemma-heartbeat}
TO=${ALARM_TO:-ci-remotesupportlivekit@gx10-645d}
SLOW=$STATE-slow          # "slow checks in a row, fast checks in a row"
SLOW_SENT=$STATE-slow-sent
SEEN=$STATE-requests      # finished requests of Gemma after our last check
HEALTH=$STATE-health      # checks with /health after the last real answer
GAP_SENT=$STATE-gap-sent  # its time: gaps before it are reported
TUNNEL_LOG=${GEMMA_TUNNEL_LOG:-${GEMMA_HOME:-$HOME/rs-gemma}/tunnel.log}
LOCAL=${GEMMA_SOCK:-${GEMMA_HOME:-$HOME/rs-gemma}/run/llm.sock}
SLOW_SECONDS=${SLOW_SECONDS:-2}   # normal: 1.0 s (15 answers, 2026-12-31)
SLOW_CHECKS=${SLOW_CHECKS:-3}
GAP_SECONDS=${GAP_SECONDS:-60}
HEALTH_CHECKS=${HEALTH_CHECKS:-4}   # between two real answers

# Prints the seconds of the answer, measured on the server (without our SSH).
# The key goes through stdin on both sides, so ps does not show it.
answers() {
  ( # shellcheck source=/dev/null
    source "$KEY_FILE"; printf 'header = "Authorization: Bearer %s"\n' "$VLLM_API_KEY" ) |
    ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 "$HOST" "sudo curl -fsS -m 10 -o /dev/null -w '%{time_total}' -K - \
      --unix-socket '$SOCK' -H 'Content-Type: application/json' \
      -d '{\"model\":\"gemma\",\"max_tokens\":24,\"messages\":[{\"role\":\"user\",\"content\":\"Count from 1 to 30.\"}]}' \
      http://gemma/v1/chat/completions" 2>/dev/null
}

healthy() {
  ssh -n -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 "$HOST" \
    "sudo curl -fsS -m 5 -o /dev/null --unix-socket '$SOCK' http://gemma/health" 2>/dev/null
}
slow_count() { local n=0; read -r n _ 2>/dev/null <"$SLOW" || true; echo "${n:-0}"; }
# True when this check must ask for a real answer.
real_due() {
  [ ! -e "$HEALTH" ] || [ -e "$STATE" ] || [ -e "$SLOW_SENT" ] || [ "$(slow_count)" != 0 ] ||
    [ "$(cat "$HEALTH")" -ge "$HEALTH_CHECKS" ]
}
note_requests() { local n; n=$(requests); echo "${n% *}" >"$SEEN"; }

# Finished and running requests of Gemma. It needs no answer of the model.
requests() {
  curl -fsS -m 5 --unix-socket "$LOCAL" http://gemma/metrics 2>/dev/null |
    awk '/^vllm:request_success_total/ {n += $NF} /^vllm:num_requests_running/ {r += $NF} END {if (NR) print n + 0, r + 0}'
}
active_calls() {
  local sql
  sql=$(sed -n 's/^ACTIVE_SQL="\(.*\)"$/\1/p' "$HERE/golive.sh")
  echo "$sql" | ssh -i "$KEY" -o BatchMode=yes -o ConnectTimeout=10 "$HOST" \
    "cd remote-support && sudo docker compose -f docker-compose.prod.yml exec -T postgres psql -U rs -d remote_support -At" 2>/dev/null
}
# True when Gemma had other requests than ours since the last check, and no call is
# active. An unknown number of calls counts as a call: better an alarm than none.
only_tests() {
  local n=${1% *} running=${1#* } last
  last=$(cat "$SEEN" 2>/dev/null)
  [ -n "$1" ] && [ -n "$last" ] || return 1
  [ "$running" != 0 ] || [ "$n" -gt "$last" ] || return 1
  [ "$(active_calls)" = 0 ]
}
gpu_jobs() {  # processes on the GPU that are not Gemma, with their heavy unit
  local pid mem unit out=""
  while IFS=', ' read -r pid mem _; do
    [ -r "/proc/$pid/cgroup" ] || continue
    unit=$(sed 's|.*/||' "/proc/$pid/cgroup" | tail -1)
    case $unit in heavy-rs-gemma-*) continue ;; esac
    out="$out${out:+, }$unit ($(cat "/proc/$pid/comm" 2>/dev/null), $mem MiB)"
  done < <(nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader 2>/dev/null)
  echo "${out:-none}"
}
recent() { [ -n "$(find "$1" -mmin -360 2>/dev/null)" ]; }

check_slow() {  # $1: seconds of the answer, $2: requests before it
  local slow=0 fast=0
  read -r slow fast 2>/dev/null <"$SLOW" || true
  if awk -v t="$1" -v max="$SLOW_SECONDS" 'BEGIN {exit !(t > max)}'; then
    if only_tests "$2"; then echo "slow ($1 s), but only our own tests use Gemma: not counted"; return; fi
    slow=$((slow + 1)) fast=0
    echo "slow: $1 s ($slow in a row)"
    if [ "$slow" -ge "$SLOW_CHECKS" ] && ! recent "$SLOW_SENT"; then
      send "Alarm: Gemma is slow. A short answer needed more than $SLOW_SECONDS s $slow times in a row (now $1 s). After 4 s without text, callers hear that the AI is not available. Other jobs on the GPU of gx10: $(gpu_jobs). Do not stop a job of another agent: ask its owner. Guide: docs/14-gemma.md (#2789)." &&
        touch "$SLOW_SENT"
    fi
  else
    slow=0 fast=$((fast + 1))
    if [ -e "$SLOW_SENT" ] && [ "$fast" -ge "$SLOW_CHECKS" ]; then
      send "Gemma is fast again: $1 s for a short answer (#2789)." && rm -f "$SLOW_SENT"
    fi
  fi
  echo "$slow $fast" >"$SLOW"
}

check_gaps() {  # reports each gap once, at most one message in 6 hours
  local from now found n sum last
  now=$(date +%s)
  # The first check starts to look now: old gaps are no news.
  [ -e "$GAP_SENT" ] || { echo "$now" >"$GAP_SENT"; return; }
  [ -e "$GAP_SENT-late" ] && recent "$GAP_SENT-late" && return
  from=$(cat "$GAP_SENT")
  # "down T": the tunnel ended. SSH needs about 15 s to see it, so the gap is longer.
  # "start": a new start of the unit; that time is no gap of the tunnel.
  found=$(awk -v from="$from" -v min="$GAP_SECONDS" '
    $1 == "start" {down = 0}
    $1 == "down" && !down {down = $2}
    $1 == "up" && down {
      gap = $2 - down + 15; if ($2 > from && gap >= min) {n++; sum += gap; last = down}
      down = 0
    }
    END {if (n) print n, sum, last}' "$TUNNEL_LOG" 2>/dev/null)
  if [ -n "$found" ]; then
    read -r n sum last <<<"$found"
    send "The tunnel to Gemma was down $n time(s) since the last report, together about $sum s, the last time at $(date -u -d "@$last" '+%m-%d %H:%M') UTC. It works again. A caller in that time heard that the AI is not available. Look at the network of gx10. Guide: docs/14-gemma.md (#2789)." || return
    touch "$GAP_SENT-late"
  fi
  echo "$now" >"$GAP_SENT"
}
send() { ${ALARM_CMD:-wl send --as rs-gemma-alarm@gx10-645d} "$TO" "$1"; }

mkdir -p "$(dirname "$HEARTBEAT")"
case $(cat "$MODE" 2>/dev/null) in
  paused*) echo "paused $(date +%s)" >"$HEARTBEAT"; echo "agreed window, no check"; exit 0 ;;
esac
if ! real_due && healthy; then
  echo $(($(cat "$HEALTH") + 1)) >"$HEALTH"
  echo "ok $(date +%s)" >"$HEARTBEAT"; echo "ok (/health)"
  note_requests
  check_gaps
  exit 0
fi
for try in 1 2 3; do
  before=$(requests)
  if seconds=$(answers); then
    if [ -e "$STATE" ]; then send "Gemma answers the production server again (#2634)." && rm -f "$STATE"; fi
    echo "ok $(date +%s)" >"$HEARTBEAT"; echo "ok ${seconds:-0} s"
    echo 0 >"$HEALTH"
    was=$(slow_count)
    check_slow "${seconds:-0}" "$before"
    note_requests
    # Slow: ask again at once. The count stays the same when only our own tests use Gemma.
    while now=$(slow_count); [ "$now" -gt "$was" ] && [ "$now" -lt "$SLOW_CHECKS" ]; do
      was=$now
      sleep "${REPEAT_SECONDS:-5}"
      before=$(requests)
      seconds=$(answers) || break   # the next check asks for a real answer again
      check_slow "${seconds:-0}" "$before"
      note_requests
    done
    check_gaps
    exit 0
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
